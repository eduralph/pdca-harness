"""The model leaves — the only points where a model is invoked (docs 03 §leaves).

The rest of the pipeline is deterministic code; models fill *artifacts*, never
decide control flow. The cycle has exactly **four beats** (Plan · Do · Check · Act);
the leaves are model touchpoints *within* those beats, not beats of their own — in
particular review, sign-off and publish are all **steps of the Check beat**. The six
leaves:

* **planner** (Plan, interactive) — the human feeds documents (e.g. a tracker CSV)
  and Claude writes ``brief.md``;
* **builder** (Do, headless) — reads ``brief.md``, writes ``patch.diff`` + the
  named test + ``build-notes.md``;
* **reviewer** (Check — review step, headless) — advisory, decorrelated, writes
  ``check-review.md``;
* **signoff** (Check — sign-off step, interactive) — Claude reviews the result
  *with* the human and records the decision token;
* **publisher** (Check — publish step, interactive) — on an accepted bundle, writes
  the contribution artifacts (the ``publish`` module does the git/draft-PR);
* **act** (Act, interactive) — reviews frozen cycles and proposes process deltas.

Two invariants live here and matter more than any prompt:

1. **Independence is a missing input.** The reviewer never sees ``build-notes.md``.
   In ``stub`` mode it simply isn't passed; in ``command`` mode the reviewer runs
   in a temp sandbox containing *only* the reviewer inputs, so the file is
   physically absent (a prompt instruction would not be enough).
2. **The builder cannot mark a PR ready.** Enforced by the ``builder`` subagent's
   tool scope + the ``builder_guard.py`` PreToolUse hook; the stub never does it.

``mode == "stub"`` writes offline placeholders (no Claude/TTY). ``mode ==
"command"`` runs the configured ``argv`` with the leaf's prompt appended, as a
subprocess in the working dir; ``interactive`` leaves inherit the terminal.
"""

from __future__ import annotations

import collections.abc
import contextlib
import contextvars
import errno
import functools
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from . import act as act_mod
from . import rubric as rubric_mod
from . import sizing, split
from . import assemble
from . import brief
from . import families
from . import gates
from . import guard
from . import handoff
from . import hold
from . import lane
from . import progress
from . import sources
from . import state
from . import worktree
from .config import Config, LeafConfig, check_leaf_concurrency_value, memory_max_value

# build-notes.md is DELIBERATELY ABSENT from this list (independence contract).
# File names only — the round's `gate-logs/` directory is seeded alongside these by
# `_seed_sandbox_gate_logs` (#403), so a check-gates.json row's `log` path resolves.
REVIEWER_INPUTS = ["patch.diff", "brief.md", "check-gates.json"]

# The interactive sign-off leaf writes its decision here; the flow reads it and
# routes it through the C6-guarded signoff.record (never a model-written §9).
SIGNOFF_DECISION = "signoff-decision"

# Where a FAILED Do builder leaves its captured error tail (#279) — the Do-side twin of the
# reviewer/advisory `check-*.error.log` (#138), so a failed batch can be post-mortem'd from
# the bundle instead of terminal scrollback.
BUILD_ERROR_LOG = "build.error.log"

# Where the Do builder's memory-telemetry samples land (the #420 bound's observability
# arm): one JSON line per heartbeat tick while the leaf runs inside its scope. The
# reviewer/advisory leaves get the same file derived from their error log —
# `check-review.error.log` → `check-review.memory.jsonl` (`_memory_log_for`).
BUILD_MEMORY_LOG = "build.memory.jsonl"
VALID_DECISIONS = frozenset({"accept", "iterate-do", "iterate-plan", "discontinue"})


# ----------------------------------------------------------------------------
# Subprocess invocation — the one place a leaf command is run.
# ----------------------------------------------------------------------------
class LeafError(subprocess.CalledProcessError):
    """A headless leaf exited non-zero. Carries ``output`` — the captured stderr tail, plus
    the leaf's own stream report of its death when there was one — so a failed leaf leaves
    recoverable error text in the bundle (#138, #506), and ``produced`` — whether the
    child did work that stands as its own (:func:`progress.run_with_heartbeat`).
    ``produced is False`` covers the two shapes of a transient-infra death: the child died
    at/near invocation, before emitting any work, where no report says why (a rate limit, a
    5xx, a network blip); or its main session's last word was the CLI's own report of a
    cause the vendor marks transient (a lost connection, an overload or 5xx, a passing
    rate-limit rejection), however much work came first. Either way a retry is likely to
    succeed — unless a signal ended it (:attr:`transient`). A spent usage limit is neither
    shape: while the stream says the account's limit is refusing requests (a subscription
    window that resets hours away), ``produced`` is ``True`` whatever the child did."""

    def __init__(self, returncode: int, cmd, output: str = "", produced: bool = False):
        super().__init__(returncode, cmd, output=output)
        self.produced = produced

    @property
    def transient(self) -> bool:
        """Worth another attempt: the leaf died of transient infra — before emitting any
        work, or on its own report of a transient API error — and **not** of a signal
        (#539). A signal death (the memory cap, the OOM killer, an operator's kill;
        ``-signum`` or a wrapper's ``128 + signum``) repeats on every attempt, so having
        said nothing first does not make it transient (#510). The harness's own timeout
        (:data:`progress.TIMEOUT_RC`) is not a signal spelling and keeps its meaning. Nor is
        a leaf transient whose stream says its usage limit is refusing requests: a spent
        subscription window refuses every attempt until it resets, hours away, so
        ``produced`` is ``True`` for it however the leaf died."""
        return not self.produced and not progress.is_signal_death(self.returncode)



def _role_injection(
    cfg: Config | None, leaf: LeafConfig, profile: families.FamilyProfile,
) -> tuple[list[str], str]:
    """How the leaf's role prompt (``leaf.agent``) reaches the model: extra argv
    (``role_injection == "flag"`` — the CLI resolves ``.claude/agents/<name>.md``
    itself) or a prompt prefix (``"inline"`` — the file's body, frontmatter
    stripped, prepended to the task prompt). Only active when the leaf names an
    ``agent`` (backward compatibility: existing configs bake ``--agent`` into
    argv and set no ``agent`` key). Best-effort: an unreadable role file degrades
    to no injection, never a crashed leaf."""
    if not leaf.agent or cfg is None:
        return [], ""
    if profile.role_injection == "flag":
        return _role_argv(cfg, leaf, profile), ""
    if profile.role_injection == "inline":
        # The role prompt's canonical, vendor-neutral source of truth is `agents/<name>.md`;
        # `.claude/agents/<name>.md` is Claude-only packaging (frontmatter + the same body)
        # generated from it. Prefer the canonical file; fall back to the legacy
        # `.claude/agents/` location for an instance rendered before the split. strip_frontmatter
        # is a no-op on the frontmatter-less canonical body and still correct on the legacy one.
        canonical = cfg.root / "agents" / f"{leaf.agent}.md"
        legacy = cfg.root / ".claude" / "agents" / f"{leaf.agent}.md"
        path = canonical if canonical.is_file() else legacy
        try:
            body = families.strip_frontmatter(path.read_text(encoding="utf-8")).strip()
        except OSError as exc:
            print(f"leaves: role prompt {path} unreadable ({exc}) — proceeding "
                  "without it", file=sys.stderr)
            return [], ""
        # Migration guard (#228): a pre-split instance kept its role prompt ONLY in the legacy
        # `.claude/agents/<name>.md` and may have CUSTOMIZED it. Now that the canonical file
        # wins, those edits would be silently shadowed. If a legacy file exists and its body
        # diverges from the canonical one we're using, say so — the fix is to migrate the edits
        # into `agents/<name>.md` (the vendor-neutral source), not to leave them stranded.
        if path == canonical and legacy.is_file():
            try:
                legacy_body = families.strip_frontmatter(legacy.read_text(encoding="utf-8")).strip()
            except OSError:
                legacy_body = body
            if legacy_body != body:
                print(f"leaves: {legacy} diverges from the canonical {canonical} and is being "
                      f"ignored — migrate any customizations into agents/{leaf.agent}.md "
                      "(the vendor-neutral role-prompt source).", file=sys.stderr)
        return [], (body + "\n\n---\n\n") if body else ""
    return [], ""


def _role_argv(cfg: Config | None, leaf: LeafConfig,
               profile: families.FamilyProfile) -> list[str]:
    """The argv :func:`_role_injection` adds for the leaf's role: ``agent_flag <agent>`` for a
    ``flag`` family, unless the leaf's argv already holds that flag; else nothing. Reads no
    file, so the codex builder's screen composes it too (:func:`_spawn_argv`, #1031)."""
    if (not leaf.agent or cfg is None or profile.role_injection != "flag"
            or not profile.agent_flag or profile.agent_flag in leaf.argv):
        return []
    return [profile.agent_flag, leaf.agent]


def _mapped_argv(leaf: LeafConfig, profile: families.FamilyProfile,
                 argv: list[str]) -> list[str]:
    """argv additions from the opt-in per-leaf ``model`` / ``effort`` keys, mapped
    through the family profile. Explicit argv is the escape hatch and always wins:
    a flag already present in ``argv`` is never added twice."""
    extra: list[str] = []
    if leaf.model and profile.model_flag and profile.model_flag not in argv:
        extra += [profile.model_flag, leaf.model]
    if leaf.effort and profile.effort_argv:
        rendered = [a.format(effort=leaf.effort) for a in profile.effort_argv]
        # The dedup probe: a "--effort"-style flag, or the key of a "-c key=value" pair.
        probe = rendered[0] if rendered[0].startswith("--") else rendered[-1].split("=", 1)[0]
        if not any(probe in a for a in argv):
            extra += rendered
    return extra


def _spawn_argv(cfg: Config | None, leaf: LeafConfig, profile: families.FamilyProfile, *,
                extra_argv: list[str] | None = None, stream_json: bool = False) -> list[str]:
    """The leaf's own command line as :func:`_invoke` spawns it, up to an interactive leaf's
    seed, in order: its argv, its role argv (:func:`_role_argv`), the ``model`` / ``effort``
    mapping (:func:`_mapped_argv`), the caller's ``extra_argv``, then the stream flags when it
    runs on its stream (:func:`_stream_on`) or, for an interactive leaf, its family's seed
    separator. A memory bound's wrapper goes in front of it, the seed after it. The one
    composition, for the spawn and for the codex and gemini builders' screens of what they
    spawn (#1031, #1098), so the two cannot read different argvs."""
    return _spawn_argv_at(cfg, leaf, profile, extra_argv=extra_argv, stream_json=stream_json)[0]


def _spawn_argv_at(cfg: Config | None, leaf: LeafConfig, profile: families.FamilyProfile, *,
                   extra_argv: list[str] | None = None, stream_json: bool = False
                   ) -> tuple[list[str], range]:
    """:func:`_spawn_argv`'s argv, and where the caller's ``extra_argv`` stands in it. The
    gemini builder's screen knows the driver's own grants by that place (#1099), which this
    one composition gives, so the screen cannot look for them anywhere they are not spawned."""
    argv = list(leaf.argv) + _role_argv(cfg, leaf, profile)
    argv += _mapped_argv(leaf, profile, argv)
    at = range(len(argv), len(argv) + len(extra_argv or []))
    argv += list(extra_argv or [])
    if _stream_on(leaf, profile, stream_json):
        argv += list(profile.stream_argv)
    if leaf.interactive and profile.seed_separator:
        # End-of-options separator between the instance's argv and the seed (#396): bare, a
        # trailing optional-value flag (claude's `--remote-control [name]`) eats the whole
        # seed as its value — RC then fails to start and the REPL opens unseeded. The
        # separator makes the #313 seed contract argv-independent (POSIX guideline 10: after
        # `--` everything is positional). Families without a verified separator keep the
        # bare-positional spawn, byte-identical.
        argv.append(profile.seed_separator)
    return argv, at


def _stream_on(leaf: LeafConfig, profile: families.FamilyProfile, stream_json: bool) -> bool:
    """Whether :func:`_invoke` runs ``leaf`` on its live tool-use stream: a headless leaf that
    asked for it (``stream_json``), of a family with one in a format :mod:`progress` reads. An
    interactive leaf keeps the terminal and runs stream-less."""
    return (not leaf.interactive and stream_json and bool(profile.stream_argv)
            and profile.stream_format in progress.STREAM_FORMATS)


# A single argv string is bounded by the OS, and an oversized interactive SEED overflows it
# with "OSError: [Errno 7] Argument list too long" before the child ever execs. Linux caps a
# single argument at MAX_ARG_STRLEN (~128 KiB) — not total ARG_MAX; Windows caps the WHOLE
# command line at 32,767 characters, which is why this is per-platform rather than one
# "portable" number. A flat POSIX budget would leave the crash intact on a platform the
# template supports (scripts/install.ps1, and the os.name == "nt" branches in act/worktree).
_SEED_ARG_BUDGET = 24 * 1024 if os.name == "nt" else 96 * 1024

#: Prefix for a spilled seed. Dot-prefixed and matched by the rendered `.gitignore`, so the
#: file never shows up as untracked in the instance's tree — keep the two in step (a test
#: asserts it).
_SEED_SPILL_PREFIX = ".pdca-prompt-"


def _seed_positional(prompt: str, workdir: Path) -> tuple[str, Path | None]:
    """The interactive REPL seed, spilling an oversized prompt to a file (issue #313).

    Interactive leaves inherit the TTY to open a REPL, so the prompt cannot ride **stdin**
    the way a headless leaf's does — it goes as ``claude "<seed>"``. The Act leaf is what
    trips the limit first: its prompt embeds the whole cross-cycle ACT INDEX, which grows
    with every frozen cycle (observed at 151,653 bytes on a mature instance), so `pdca flow`
    began dying the moment it auto-ran Act. Any interactive leaf can hit it — a large
    planner or sign-off batch does the same.

    Over budget, the prompt is written to a scratch file **inside ``workdir``** — the REPL's
    cwd, so it reads it with no out-of-tree permission prompt — and the seed becomes a short
    pointer. Under budget the prompt is passed inline, byte-for-byte as before.

    Measured in BYTES, not characters: the OS limit is on the encoded argument, and a prompt
    of mostly non-ASCII would otherwise pass a character-count check and still fail to exec.

    Returns ``(seed, spill|None)``; the caller unlinks ``spill`` once the session ends.
    """
    if len(prompt.encode("utf-8")) <= _SEED_ARG_BUDGET:
        return prompt, None
    fh = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=workdir,
        prefix=_SEED_SPILL_PREFIX, suffix=".md", delete=False)
    with fh:
        fh.write(prompt)
    spill = Path(fh.name)
    seed = (
        "Your full instructions were too large to pass on the command line, so they "
        f"were written to `{spill.name}` in your current directory. Read that file in "
        "full now — it IS your prompt (task and context) — then carry it out."
    )
    return seed, spill


# ----------------------------------------------------------------------------
# Leaf memory bound (issue #420)
#
# The harness already bounds the other two resources a leaf can exhaust — wall clock
# (`progress.run_with_heartbeat(timeout=…)`, #368) and disk (`[driver].sweep_worktrees`,
# #297). Memory was the one left unbounded, and unbounded means UNATTRIBUTABLE: two
# concurrent reviewer leaves wrote ~69 GB of cold build trees, systemd-oomd killed the
# whole terminal cgroup for memory pressure, and the run's entire Check band vanished
# with nothing in any gate log to say why — oomd kills the *cgroup*, not the offending
# process, so the driver simply disappears. A bound puts each leaf in its own cgroup, so
# the kernel reaps the offender INSIDE that scope: the leaf exits non-zero, `_invoke`
# raises LeafError, and `_invoke_leaf_resilient` records it as that leaf's failure (#138).
#
# The facility is a systemd transient SCOPE: `--scope` execs the leaf as a direct child in
# the caller's session, so it keeps the parent terminal (the interactive leaves are REPLs
# the human types into) and its stdio, exit status and process group behave exactly as an
# unwrapped spawn — unlike a `--pty`/service unit, which would take the tty away.
_MEMORY_CAP_ARGV = ("systemd-run", "--user", "--scope", "--quiet", "--collect")

# Property sets, richest first; the probe below picks the first this host accepts, so an
# older systemd (or one without swap accounting) still gets a hard cap instead of nothing.
#   MemoryMax      — the hard limit: the kernel OOM-kills inside the scope at this point.
#   MemorySwapMax=0 — swapping does not relieve the pressure that killed the run, it just
#                    converts an attributable kill into machine-wide thrash.
#   ManagedOOMMemoryPressure=kill — give systemd-oomd a scope-sized target, so the leaf's
#                    own cgroup is what dies under pressure rather than the session's.
_MEMORY_CAP_PROPERTY_TIERS = (
    ("MemoryMax={bound}", "MemorySwapMax=0", "ManagedOOMMemoryPressure=kill"),
    ("MemoryMax={bound}", "MemorySwapMax=0"),
    ("MemoryMax={bound}",),
)

#: Seconds allowed for the availability probe (a `systemd-run … true`). Bounded for the
#: same reason the leaf is: a probe that hangs would hang the whole beat.
_MEMORY_CAP_PROBE_TIMEOUT = 15

#: The facility decision, resolved ONCE per bound per process: ``bound → wrapper argv``
#: (``[]`` = this host cannot enforce it). Probing per spawn instead would pay a
#: subprocess for every leaf and — worse — let a transient systemd hiccup unbound ONE
#: leaf of a run while its siblings stayed capped, which is precisely the unattributable
#: state this issue exists to remove: a run is either bounded or it is not, and it says
#: which exactly once. A process is one `pdca` run, so this is per-run.
_MEMORY_CAP_DECISION: dict[str, list[str]] = {}


def _leaf_memory_bound(leaf: LeafConfig, cfg: Config | None) -> str:
    """The configured bound for this leaf, or ``""`` for "unbounded" (#420).

    ``[leaves.*].memory_max`` wins over ``[driver].leaf_memory_max`` (the per-leaf
    escape hatch, mirroring "explicit argv always wins"), and an explicit ``"off"``
    at either level means unbounded. Unset at both — the default — is ``""``: no
    wrapping, no new process, byte-identical argv. ``cfg`` may be ``None``.
    """
    bound = (getattr(leaf, "memory_max", "") or "").strip()
    if not bound:
        bound = (getattr(cfg, "leaf_memory_max", "") or "").strip() if cfg else ""
    return "" if bound.lower() == "off" else bound


def _memory_cap_supported(argv: list[str]) -> bool:
    """Does this host actually accept this wrapper? Probed by running it over ``true``.

    A configured-but-unenforceable bound must be a documented NO-OP, never a hard
    failure (the #213 treatment of a declared-but-missing host resource): the harness
    also runs where there is no systemd/user manager at all, and a wrapper that fails
    to exec would take down every leaf in the system rather than bound it. Probing the
    exact argv — launcher plus properties — is the only honest availability answer:
    `which systemd-run` says nothing about whether the user manager is reachable or the
    properties are understood. Any failure, timeout or missing binary ⇒ unsupported.
    """
    try:
        return subprocess.run([*argv, "true"], capture_output=True,
                              timeout=_MEMORY_CAP_PROBE_TIMEOUT).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _memory_cap_prefix(leaf: LeafConfig, cfg: Config | None) -> list[str]:
    """The wrapper argv that confines this leaf's spawn, or ``[]`` (#420).

    ``[]`` — meaning "spawn exactly as today" — for both no-op cases: no bound
    configured, and a bound this host cannot enforce. The host probe runs once per
    bound per process (``_MEMORY_CAP_DECISION``), so the answer — and the note when it
    is "cannot" — is the run's, not each spawn's.
    """
    bound = _leaf_memory_bound(leaf, cfg)
    if not bound:
        return []
    if bound not in _MEMORY_CAP_DECISION:
        _MEMORY_CAP_DECISION[bound] = _resolve_memory_cap(bound)
    return list(_MEMORY_CAP_DECISION[bound])


def _resolve_memory_cap(bound: str) -> list[str]:
    """Probe this host for a wrapper that enforces ``bound``; ``[]`` if none does (#420)."""
    for properties in _MEMORY_CAP_PROPERTY_TIERS:
        argv = [*_MEMORY_CAP_ARGV]
        for prop in properties:
            argv += ["--property", prop.format(bound=bound)]
        argv.append("--")
        if _memory_cap_supported(argv):
            return argv
    print(f"leaves: memory bound {bound!r} is configured but this host cannot enforce it "
          "(no usable `systemd-run --user --scope`) — running every leaf unbounded",
          file=sys.stderr)
    return []


# ----------------------------------------------------------------------------
# Leaf memory telemetry — the #420 bound's observability arm.
#
# The bound made an OOM kill ATTRIBUTABLE (the leaf's own scope dies, not the session),
# but not EXPLAINABLE: the kernel's task table names bare comms ("python3" ×1187), the
# stderr tail of a SIGKILLed leaf is empty, and by the time a human looks, the scope —
# and with `--collect` its cgroup, including `memory.peak` — is gone. The measured
# incident: a builder's test run forked ~1200 python3 processes in under a minute,
# filled its 16G scope, and the only artifact was "died with SIGKILL".
#
# So: while a capped headless leaf runs, sample its scope cgroup on every heartbeat
# tick (the harness is already awake then) and append one JSON line per sample to a
# bundle-local `*.memory.jsonl` — memory used, process count, and the top command
# lines by RSS, aggregated by argv so a fork storm reads as `1187× python3 -m
# unittest …` rather than 1187 rows. On a failed leaf, a post-mortem — the last
# sample plus the systemd/kernel journal's account of the scope's death — rides the
# existing stderr-tail capture into `*.error.log`. Everything here is best-effort by
# the `status`-probe contract: an observer can never break the run it observes.
# ----------------------------------------------------------------------------

#: How many distinct command lines a sample keeps (largest total RSS first). A storm
#: is by definition one command repeated, so the interesting set is tiny.
_MEMORY_TOP_COMMANDS = 5

#: Journal lines kept in a post-mortem, per source (systemd's and the kernel's).
_MEMORY_JOURNAL_LINES = 20


def _memory_log_for(error_log: Path) -> Path | None:
    """The telemetry file that pairs with a leaf's error log, or ``None``.

    Derived, not configured: every resilient leaf already names a ``*.error.log``,
    and the two files are two halves of the same post-mortem (what the leaf said /
    what it consumed), so they must sit next to each other under the same stem.
    """
    if not error_log.name.endswith(".error.log"):
        return None
    stem = error_log.name[:-len(".error.log")]
    return error_log.with_name(stem + ".memory.jsonl")


def _fmt_bytes(n: int) -> str:
    """`memory.current` for a heartbeat line: '512MB', '15.9GB'."""
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f}GB"
    return f"{n // (1024 ** 2)}MB"


def _scope_journal(unit: str, since: float) -> list[str]:
    """systemd's and the kernel's account of a scope's death, best-effort.

    Two sources because the story is split across them: the user manager logs the
    verdict ("Failed with result 'oom-kill'", the memory peak), the kernel logs the
    cause (which task invoked the OOM killer, the cgroup's anon/file breakdown).
    Kernel lines are matched on the unit name OR the OOM phrases — the memcg kill
    line ("Memory cgroup out of memory: Killed process …") does not carry the unit.
    ``since`` (epoch seconds, the leaf's spawn) bounds both reads: without it, a
    previous run's OOM kill matches the phrases and lands in THIS leaf's
    post-mortem, which is precisely the misattribution telemetry exists to end.
    Any failure — no journalctl, no permission, a hung journal — returns what was
    gathered so far: this runs inside a post-mortem, where raising loses the log
    that prompted it.
    """
    lines: list[str] = []
    stamp = f"@{int(since)}"
    try:
        if unit:
            out = subprocess.run(
                ["journalctl", "--user", "-q", "--no-pager", "-u", unit,
                 "--since", stamp, "-n", str(_MEMORY_JOURNAL_LINES)],
                capture_output=True, text=True, timeout=10).stdout
            lines += [f"systemd: {ln}" for ln in out.splitlines() if ln.strip()]
        out = subprocess.run(
            ["journalctl", "-q", "-k", "--no-pager", "--since", stamp, "-n", "2000"],
            capture_output=True, text=True, timeout=10).stdout
        oomish = ("oom", "out of memory")
        kern = [ln for ln in out.splitlines()
                if (unit and unit in ln) or any(s in ln.lower() for s in oomish)]
        lines += [f"kernel: {ln}" for ln in kern[-_MEMORY_JOURNAL_LINES:]]
    except Exception:  # noqa: BLE001 — diagnostics must never mask the failure they explain
        pass
    return lines


class _MemoryTelemetry:
    """One capped headless leaf's scope observer; ``tick`` is the heartbeat hook.

    Instantiated per spawn (attempts under `_invoke_leaf_resilient` each get their
    own, appending to the same file with a fresh ``spawn`` record as the boundary).
    ``proc_root`` / ``cgroup_root`` exist for the tests, which point them at a fake
    tree — there is no hermetic way to fake a real scope.
    """

    def __init__(self, log: Path, bound: str, *,
                 proc_root: Path = Path("/proc"),
                 cgroup_root: Path = Path("/sys/fs/cgroup")) -> None:
        self.log = log
        self.bound = bound
        self.proc_root = proc_root
        self.cgroup_root = cgroup_root
        self.cgroup: Path | None = None  # discovered lazily: the scope outlives no race
        self.unit = ""
        self.start = time.monotonic()
        self.wall_start = time.time()  # bounds the post-mortem's journal harvest
        self.last: dict | None = None
        self._append({"event": "spawn", "bound": bound})

    # -- the heartbeat hook ----------------------------------------------------------
    def tick(self, pid: int) -> str:
        """Sample the scope; return a short suffix for the tick line ('' = nothing).

        Returns '' — and logs nothing — until the child is observed in a cgroup of
        its OWN (the scope): sampling the cgroup it shares with the harness would
        attribute the whole terminal session to the leaf, which is exactly the
        unattributable state #420 removed.
        """
        try:
            return self._sample(pid)
        except Exception:  # noqa: BLE001 — the observer contract (progress.py `status`)
            return ""

    def _sample(self, pid: int) -> str:
        if self.cgroup is None:
            self._discover(pid)
        if self.cgroup is None:
            return ""
        mem = int((self.cgroup / "memory.current").read_text())
        try:
            peak = int((self.cgroup / "memory.peak").read_text())
        except (OSError, ValueError):  # memory.peak needs Linux ≥ 5.19
            peak = None
        pids = [int(p) for p in (self.cgroup / "cgroup.procs").read_text().split()]
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsed": round(time.monotonic() - self.start, 1),
            "unit": self.unit,
            "memory": mem,
            "peak": peak,
            "procs": len(pids),
            "top": self._top_commands(pids),
        }
        self.last = record
        self._append(record)
        return f"mem {_fmt_bytes(mem)}/{self.bound} · {len(pids)} procs"

    def _discover(self, pid: int) -> None:
        """Find the child's scope cgroup — but only once it differs from our own.

        Right after the spawn, `systemd-run` has not necessarily entered its scope
        yet, and an unwrapped child never leaves the harness's cgroup at all; both
        look identical here and both must sample nothing.
        """
        own = (self.proc_root / "self" / "cgroup").read_text()
        child = (self.proc_root / str(pid) / "cgroup").read_text()
        if child == own:
            return
        for line in child.splitlines():  # cgroup v2: the single '0::/path' entry
            if line.startswith("0::"):
                path = line[len("0::"):].strip()
                self.cgroup = self.cgroup_root / path.lstrip("/")
                self.unit = self.cgroup.name
                return

    def _top_commands(self, pids: list[int]) -> list[dict]:
        """The scope's population, aggregated by command line, largest RSS first.

        The aggregation is the diagnosis: the kernel's own OOM table lists bare
        comms one row per task, which for the measured incident read as 1187
        indistinguishable "python3" rows — the *argv* (which test, which runner)
        is the datum it lacked, and per-cmdline grouping is what turns a storm
        into one legible line.
        """
        page = os.sysconf("SC_PAGE_SIZE")
        groups: dict[str, list[int]] = {}  # cmd → [count, rss_bytes]
        for p in pids:
            try:
                raw = (self.proc_root / str(p) / "cmdline").read_bytes()
                # Collapse ALL whitespace, not just the NUL separators: an argv
                # carrying newlines (`python3 -c "…\n…"`) would otherwise break the
                # post-mortem's one-command-one-line layout.
                cmd = " ".join(raw.replace(b"\0", b" ").decode(errors="replace").split())
                if not cmd:  # kernel thread / zombie: fall back to the bare comm
                    cmd = (self.proc_root / str(p) / "comm").read_text().strip()
                rss = int((self.proc_root / str(p) / "statm").read_text().split()[1]) * page
            except (OSError, ValueError, IndexError):
                continue  # raced with an exit — the scope's population is a moving target
            entry = groups.setdefault(cmd[:160], [0, 0])
            entry[0] += 1
            entry[1] += rss
        top = sorted(groups.items(), key=lambda kv: kv[1][1], reverse=True)
        return [{"cmd": cmd, "n": n, "rss": rss}
                for cmd, (n, rss) in top[:_MEMORY_TOP_COMMANDS]]

    # -- the failure path ------------------------------------------------------------
    def post_mortem(self, rc: int) -> str:
        """The death explained, for the `*.error.log` capture: last sample + journal.

        Appended to the LeafError's ``output`` by `_invoke` so it rides the existing
        #138/#279 capture into the bundle — the error log a human already opens on a
        failed leaf is where the explanation belongs, not a fourth file.
        """
        try:
            journal = _scope_journal(self.unit, self.wall_start)
            self._append({"event": "exit", "rc": rc, "journal": journal})
            lines = [f"----- memory telemetry (bound {self.bound}) -----"]
            if self.last is not None:
                age = round(time.monotonic() - self.start - self.last["elapsed"])
                head = (f"last sample {age}s before exit: "
                        f"{_fmt_bytes(self.last['memory'])} used")
                if self.last.get("peak"):
                    head += f" (peak {_fmt_bytes(self.last['peak'])})"
                head += f", {self.last['procs']} processes in {self.unit or 'the scope'}"
                lines.append(head)
                lines += [f"  {t['n']}× {t['cmd']} — {_fmt_bytes(t['rss'])}"
                          for t in self.last["top"]]
            else:
                lines.append("no sample captured (the leaf died before the first tick, "
                             "or it never entered a scope)")
            lines += [f"  {ln}" for ln in journal]
            lines.append(f"samples: {self.log}")
            return "\n" + "\n".join(lines) + "\n"
        except Exception:  # noqa: BLE001 — never mask the failure being explained
            return ""

    def _append(self, record: dict) -> None:
        try:
            with self.log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass  # a read-only bundle costs the telemetry, never the leaf


def _inherited_env(drop: collections.abc.Iterable[str] = ()) -> dict[str, str]:
    """This process's environment without the keys named in ``drop``."""
    gone = frozenset(drop)
    return {k: v for k, v in os.environ.items() if k not in gone}


def _leaf_env(env: dict | None,
              drop: collections.abc.Iterable[str] = ()) -> dict[str, str] | None:
    """The environment :func:`_invoke` starts a leaf with, given its ``env`` overlay and
    its ``drop_env`` set: this process's own without the dropped keys, then ``env`` laid
    over it. None — the leaf inherits this process's environment unchanged — when neither
    is given."""
    drop = tuple(drop)
    return {**_inherited_env(drop), **(env or {})} if env or drop else None


# Where `scripts/install-leaf-sandbox.sh` puts its copy of `bwrap` (issue #950), and the
# system `bwrap` it copies. On a host that restricts unprivileged user namespaces (Ubuntu ≥
# 24.04's AppArmor `bwrap-userns-restrict`), the stock /usr/bin/bwrap cannot create the NESTED
# namespace Claude Code's seccomp helper needs, so the leaf sandbox cannot start. The installer
# gives this one copy an AppArmor profile granting `userns` and nothing else, and keeps it alone
# in this directory, so putting the directory first on PATH shadows no other command.
SANDBOX_BIN_DIR = Path("/usr/local/lib/pdca-harness/sandbox-bin")
SYSTEM_BWRAP = Path("/usr/bin/bwrap")


def _root_owned_unwritable(path: Path, *, is_dir: bool) -> bool:
    """``path`` exists as the expected kind and is not a symlink, is owned by uid 0 and is
    neither group- nor other-writable. Any error ⇒ False: an unprovable path is not trusted."""
    if os.path.islink(path):
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    kind_ok = stat.S_ISDIR(st.st_mode) if is_dir else stat.S_ISREG(st.st_mode)
    return kind_ok and st.st_uid == 0 and not (st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def _same_bytes(a: Path, b: Path) -> bool:
    """``a`` and ``b`` are both regular files with the same bytes. Any error ⇒ False."""
    try:
        sa, sb = os.stat(a), os.stat(b)
        if not (stat.S_ISREG(sa.st_mode) and stat.S_ISREG(sb.st_mode)) \
                or sa.st_size != sb.st_size:
            return False
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def sandbox_bin_dir() -> Path | None:
    """:data:`SANDBOX_BIN_DIR` when it may go on a claude leaf's ``PATH``, else None. Fail
    closed: what this cannot show is not trusted. It may when

    * it and its ``bwrap`` are owned by uid 0, neither is group- or other-writable, and neither
      is a symlink: a directory on PATH that anyone else can write lets them plant any command
      a leaf runs (the installer refuses the same layouts);
    * it holds ``bwrap`` and nothing else: anything more would shadow that name further down
      PATH for every command the leaf runs;
    * this process can execute that ``bwrap``: a PATH lookup skips one it cannot, so the leaf
      would run the next ``bwrap`` on PATH while the directory claimed to supply it;
    * that ``bwrap`` has the same bytes as :data:`SYSTEM_BWRAP`, the file it is a copy of. A
      copy that a bubblewrap upgrade or removal left behind, because the refresh could not
      replace or remove it, is stale and is not used."""
    d = SANDBOX_BIN_DIR
    bwrap = d / "bwrap"
    if not (_root_owned_unwritable(d, is_dir=True)
            and _root_owned_unwritable(bwrap, is_dir=False)):
        return None
    try:
        alone = os.listdir(d) == ["bwrap"]
    except OSError:
        return None
    if not (alone and os.access(bwrap, os.X_OK)):
        return None
    return d if _same_bytes(bwrap, SYSTEM_BWRAP) else None


def sandbox_path(path: str) -> str:
    """``path`` (a ``PATH`` value) as a claude leaf gets it: a trusted :func:`sandbox_bin_dir`
    goes first, whether or not the rest of ``path`` has a ``bwrap`` of its own, so the leaf runs
    that copy. Only the ``gh`` guard shim directories that :func:`guard.shim_env` put at the head
    stay ahead of it, because they must keep answering for ``gh``. An untrusted copy leaves
    ``path`` unchanged. ``pdca doctor`` looks up the leaf sandbox's dependencies, and the
    ``bwrap`` it probes, on this same value, so it reports on what the leaf runs."""
    d = sandbox_bin_dir()
    if d is None:
        return path
    parts = [p for p in path.split(os.pathsep) if p != str(d)] if path else []
    shims = guard.shim_dirs()
    i = 0
    while i < len(parts) and parts[i] in shims:
        i += 1
    parts.insert(i, str(d))
    return os.pathsep.join(parts)


def _with_sandbox_bin(run_env: dict[str, str] | None,
                      profile: families.FamilyProfile) -> dict[str, str] | None:
    """``run_env`` with :func:`sandbox_path` applied to its ``PATH``, for a family whose
    sandbox is Claude Code's (``settings_scope_argv``) only (issue #950). A copy, never the
    input mutated (the :func:`guard.shim_env` rule). ``run_env`` comes back as given (None
    stays None) when the rule does not apply, the copy is not trusted, or the env has no
    ``PATH`` to extend: a ``drop_env`` that names it is respected, not undone."""
    if not profile.settings_scope_argv:
        return run_env
    base = os.environ if run_env is None else run_env
    old = base.get("PATH")
    if old is None:
        return run_env
    new = sandbox_path(old)
    return run_env if new == old else {**base, "PATH": new}


def _invoke(
    leaf: LeafConfig,
    workdir: Path,
    prompt: str,
    *,
    label: str = "",
    status=None,
    stream_json: bool = False,
    env: dict | None = None,
    extra_argv: list[str] | None = None,
    cfg: Config | None = None,
    memory_log: Path | None = None,
    on_event=None,
    profile: families.FamilyProfile | None = None,
    drop_env: collections.abc.Iterable[str] = (),
    on_spawn: collections.abc.Callable[[], None] | None = None,
) -> None:
    """Run the leaf's configured command in ``workdir``, feeding it ``prompt``.

    Interactive leaves get the prompt as a *seed positional* (``claude "<prompt>"``)
    and inherit the parent terminal (a REPL); a non-zero exit (the human leaving
    the session) is not fatal. Headless leaves get the prompt on **stdin**, not as
    a trailing positional — a variadic option such as ``--allowedTools`` would
    otherwise swallow the prompt arg (claude then errors "Input must be provided…").

    ``label`` / ``status`` decorate the headless heartbeat (which leaf, and a live
    snapshot of its work — see :func:`progress.bundle_activity`). ``stream_json``
    (Tier 3) asks for the live tool-use stream when the leaf's family profile has
    one (``profile.stream_argv``, e.g. claude's ``--output-format stream-json``);
    families without a stream format ignore it. ``cfg`` enables the profile-driven
    extras (role injection, model/effort mapping, ``[families.*]`` overrides);
    ``None`` falls back to the built-in profile for the leaf's family.

    Both branches spawn inside the leaf's configured memory bound when there is one
    (``[driver].leaf_memory_max`` / ``[leaves.*].memory_max``, issue #420) — see
    :func:`_memory_cap_prefix`. Unset (the default) or unenforceable on this host ⇒
    the argv spawned here is byte-identical to what it was before that knob existed.

    ``memory_log``, when given AND the bound is actually in force, turns on the
    bound's observability arm for a headless leaf (:class:`_MemoryTelemetry`): scope
    samples land there as JSONL, the heartbeat line grows a ``mem …/… · N procs``
    suffix, and a failing leaf's :class:`LeafError` carries a memory post-mortem in
    its ``output``. Unbounded or interactive spawns ignore it — without a scope
    there is nothing attributable to sample.

    ``on_event`` is handed to :func:`progress.run_with_heartbeat` (issue #526): it sees
    every decoded event of the leaf's stream, a successful run's included — the only
    view a caller gets of what happened inside a run that exited 0. Ignored when the
    run has no stream (``stream_json`` off, a stream-less family, an interactive leaf).

    ``profile``, when given, drives the spawn instead of ``leaf.family``'s: a Check leaf the
    harness confines passes the BUILT-IN one, so no override adds argv it never read (#936).

    ``drop_env`` names keys the leaf must NOT inherit from this process's environment: an
    ``env`` overlay can only add or blank a key, never remove one (issue #931). ``env`` is
    applied after the drop, so a key in both ends up with the overlay's value. A drop set
    takes effect even when ``env`` is empty or None. Neither given ⇒ the leaf inherits this
    process's environment unchanged, as before.

    ``on_spawn``, when given, is called once the leaf's process has started — never for a
    command that could not be started (not installed, not executable, a script whose ``#!``
    interpreter is not there, or whose ``#!/usr/bin/env`` line names a command the run's
    ``PATH`` lacks: :func:`_env_shebang_missing`), which raises as the spawn would (#1052).
    Do's builder uses it to tell a launch that never happened from one whose builder ran.
    Under a memory bound the process spawned is the wrapper, which starts whether the leaf's
    command can be executed or not, so with ``on_spawn`` given the wrapper runs that command
    through a probe that says whether its exec succeeded (:func:`_exec_watched`). A wrapper
    that exits before it runs the probe raises :class:`LeafError` with its exit, an
    interactive leaf's too: no leaf started, so that exit is no human leaving a session. Not
    given ⇒ both spawns are as before.
    """
    profile = profile or families.resolve(leaf.family, cfg.families if cfg else None)
    prompt_prefix = _role_injection(cfg, leaf, profile)[1]
    # The leaf's own command line, its stream flags included when it runs on its stream: one
    # composition, which the codex and gemini builders' screens read too (#1031, #1098).
    argv = _spawn_argv(cfg, leaf, profile, extra_argv=extra_argv, stream_json=stream_json)
    use_stream = _stream_on(leaf, profile, stream_json)
    # Confine the spawn to its configured memory bound (#420). One decision for BOTH
    # branches below — a bound that covered only the headless leaves would be a lie for
    # half of them. `[]` (unset, or a host that cannot enforce it) leaves argv untouched,
    # so the default spawn is byte-identical to before. Prepended here, ahead of the
    # interactive seed: everything after the wrapper's `--` is the leaf's own command line,
    # in its original order.
    cap = _memory_cap_prefix(leaf, cfg)
    argv = cap + argv
    prompt = prompt_prefix + prompt
    # The leaf sandbox's bwrap copy (#950): one PATH rule for the interactive and headless
    # spawns below.
    run_env = _with_sandbox_bin(_leaf_env(env, drop_env), profile)
    if on_spawn is not None and leaf.argv:
        # A script whose `#!/usr/bin/env` line names a command the run's PATH lacks: the
        # kernel execs `env`, which starts, finds no such command and exits 127, so the spawn
        # (and the probe below) succeed for a leaf that never started (#1052). Looked for
        # first, and raised as a spawn of a missing command raises.
        missing = _env_shebang_missing(leaf.argv[0], workdir, run_env)
        if missing is not None:
            raise FileNotFoundError(
                errno.ENOENT, f"{os.strerror(errno.ENOENT)} (named by the `#!/usr/bin/env` "
                f"line of {leaf.argv[0]}, looked for on the leaf's PATH)", missing)
    if leaf.interactive:
        # The seed may be spilled to a file when it would blow the OS single-argument
        # limit (#313). `finally` so a non-zero exit or a raising spawn still cleans up;
        # a SIGKILLed session can still orphan one, which is why the name is gitignored.
        seed, spill = _seed_positional(prompt, workdir)
        # argv already ends on the family's end-of-options separator, where it has one
        # (#396, `_spawn_argv`): the seed goes right after it.
        try:
            if on_spawn is None:
                subprocess.run(argv + [seed], cwd=workdir, env=run_env)
            else:
                # `subprocess.run`, opened up so `on_spawn` is told once the child exists
                # (#1052): the same wait, and the same kill if that wait is interrupted.
                with _exec_watched(argv, len(cap), on_spawn) as (spawn, fds, started), \
                        subprocess.Popen(spawn + [seed], cwd=workdir, env=run_env,
                                         pass_fds=fds) as child:
                    ran = started() is not False   # False: the wrapper never ran the probe
                    try:
                        rc = child.wait()
                    except BaseException:
                        child.kill()
                        raise
                if not ran:
                    # No leaf started, so its wrapper's exit is a failed launch, not a human
                    # leaving the session: raised as a headless spawn raises it (#1052), and
                    # not retried, as for any leaf with no stream to say why it died.
                    raise LeafError(rc, argv, produced=True, output=(
                        f"the memory bound's wrapper exited {rc} before it ran the leaf's "
                        "command, so the leaf never started"))
        finally:
            if spill is not None:
                spill.unlink(missing_ok=True)
        return
    # Headless: feed the prompt on stdin (a trailing positional would be swallowed
    # by a variadic --allowedTools) and tick a heartbeat, since `claude -p` prints
    # nothing until it finishes (minutes) and would otherwise look hung.
    # progress.py's stream reader dispatches on the family's stream_format; a family
    # declaring a format it doesn't recognize runs stream-less (heartbeat Tiers 1+2), and
    # its argv carries no stream flags (`_spawn_argv`, above).
    # tee_stderr regardless: the stream path already tees, and a stream-LESS family
    # (generic, gemini) otherwise captures nothing at all, so its `*.error.log` reads
    # "(no output captured)" — a post-mortem artifact that explains nothing (#286 review).
    # Observe the scope only when there IS one (`cap`): telemetry against an unwrapped
    # spawn would sample the cgroup the leaf shares with the harness — the whole
    # session's numbers attributed to one leaf, worse than no numbers.
    telemetry = (_MemoryTelemetry(memory_log, _leaf_memory_bound(leaf, cfg))
                 if cap and memory_log is not None else None)
    with _exec_watched(argv, len(cap), on_spawn) as (spawn, fds, started):
        rc, output, produced = progress.run_with_heartbeat(
            spawn, cwd=workdir, input_text=prompt, label=label, status=status,
            stream_json=use_stream, tee_stderr=True, stream_format=profile.stream_format,
            env=run_env, telemetry=telemetry.tick if telemetry else None, on_event=on_event,
            on_spawn=started, pass_fds=fds)
    if rc != 0:
        if telemetry is not None:
            # The death explained next to the death reported: the post-mortem rides
            # `output` into the same `*.error.log` the stderr tail lands in.
            output = (output or "") + telemetry.post_mortem(rc)
        # Only the stream path says how the leaf died — whether a session started, whether
        # it ended on the vendor's own transient report, and whether its usage limit was
        # refusing requests (#539). Without it (a stream-less family) we can tell none of
        # that from a substantive failure, so report produced=True → not transient, not
        # retried — preserving the prior immediate-placeholder behavior for non-stream
        # leaves.
        raise LeafError(rc, argv, output=output, produced=produced or not use_stream)


#: What a memory bound's wrapper runs in place of the leaf's own command when Do needs to know
#: that command started (:func:`_exec_watched`, #1052): ``python -I -c <this> <fd> <command…>``.
#: It writes ``+`` to ``fd`` (it ran), marks ``fd`` close-on-exec and execs the command as an
#: unwrapped spawn would (``os.execvp``: the same ``PATH`` search, the same first error). An
#: exec that succeeds closes ``fd``; one that fails writes its errno there, and the probe
#: exits 127.
_EXEC_PROBE = ("import os, sys\n"
               "fd = int(sys.argv[1])\n"
               "os.write(fd, b'+')\n"
               "os.set_inheritable(fd, False)\n"
               "try:\n"
               "    os.execvp(sys.argv[2], sys.argv[2:])\n"
               "except OSError as exc:\n"
               "    os.write(fd, str(exc.errno or 0).encode())\n"
               "os._exit(127)\n")


@contextlib.contextmanager
def _exec_watched(argv: list[str], at: int, on_spawn):
    """``(spawn argv, pass_fds, on_spawn)`` for a spawn of ``argv``, whose first ``at`` words
    are a memory bound's wrapper (#1052). The wrapper starts whether the leaf's own command
    can be executed or not — ``systemd-run`` says it could not execute it and exits 1 — so
    ``on_spawn`` would count a builder that never started. With ``on_spawn`` given and a
    wrapper there, the wrapper runs :data:`_EXEC_PROBE` with one end of a pipe, and the
    ``on_spawn`` handed back reads the pipe once the wrapper is spawned: it calls the caller's
    own when the leaf's command was executed; raises the ``OSError`` an unwrapped spawn would
    have raised (``FileNotFoundError`` for a command, or the interpreter its ``#!`` line names,
    that is not there) when its exec failed; and calls nothing, returning False, when the
    probe never ran (the wrapper failed before it), since then neither did the command. A
    headless spawn then fails on the wrapper's own exit (``systemd-run``, the one wrapper
    :func:`_memory_cap_prefix` makes, exits 1 when it runs nothing), and an interactive
    spawn raises on that False. Anything else — no ``on_spawn``, no wrapper, no POSIX — is
    handed back as given."""
    if on_spawn is None or not at or len(argv) <= at or os.name != "posix" \
            or not sys.executable:
        yield argv, (), on_spawn
        return
    cmd = argv[at]
    ends = dict(zip(("r", "w"), os.pipe()))

    def close(end: str) -> None:
        fd = ends.pop(end, None)
        if fd is not None:
            os.close(fd)

    def started() -> bool:
        close("w")
        got = b""
        while chunk := os.read(ends["r"], 64):
            got = (got + chunk)[:64]
        close("r")
        if got[:1] != b"+":
            return False  # the probe never ran, so neither did the leaf's own command
        if len(got) > 1:
            code = (int(got[1:]) if got[1:].isdigit() else 0) or errno.ENOEXEC
            raise OSError(code, os.strerror(code), cmd)
        on_spawn()
        return True

    try:
        yield ([*argv[:at], sys.executable, "-I", "-c", _EXEC_PROBE, str(ends["w"]),
                *argv[at:]], (ends["w"],), started)
    finally:
        close("w")
        close("r")


#: How much of a script the kernel reads for its ``#!`` line (Linux's ``BINPRM_BUF_SIZE``),
#: and so all :func:`_env_shebang_missing` reads of it.
_SHEBANG_MAX = 256

#: Words a ``#!/usr/bin/env`` line may hold before the command it names that leave where
#: ``env`` looks for that command as it was (:func:`_env_shebang_missing`): ``-S`` splits the
#: rest of the line into words (the kernel hands ``env`` all of it as one), ``-v`` traces.
_ENV_PLAIN_FLAGS = frozenset({"-S", "--split-string", "-v", "--debug"})


def _env_shebang_missing(cmd: str, workdir: Path, run_env: dict | None) -> str | None:
    """The command ``X`` that a ``#!/usr/bin/env [flags] X`` line has ``env`` run, when the
    leaf's own command ``cmd`` is a script with such a line and ``X`` is not on the run's
    ``PATH``; else None (#1052). ``cmd`` is found as its spawn finds it: on that ``PATH``, or
    from ``workdir`` when it names a directory. For such a script the kernel execs ``env``,
    which starts, says it found no ``X`` and exits 127: the spawn succeeds, and so does a
    memory bound's exec probe (:func:`_exec_watched`), for a builder that never started.

    Judged only when that is sure. Linux hands ``env`` all that follows it on the line as one
    word, which only ``-S`` splits: unless that word begins with ``-S`` it is ``X`` whole,
    spaces and all (``#!/usr/bin/env node --flag`` has ``env`` look for a ``node --flag``),
    and one that begins with another option or holds an ``=`` is not judged. Split (after
    ``-S``, or where the system splits the line itself), the words are cut at spaces and
    tabs, as ``env -S`` cuts them; ``-S``, ``-v`` and ``NAME=VALUE`` words before ``X`` are
    passed over. Anything else there that could change where ``env`` looks (``-i``, ``-u``,
    ``-C``, ``-P``, an assignment to ``PATH``), an ``X`` that ``env -S`` would rewrite (a
    quote, a ``$``, a backslash) and a file that is no regular file, or cannot be read
    without waiting, are not judged: None. So is a script whose ``env`` is not there, which
    its spawn fails on. Never raises."""
    try:
        path = os.pathsep.join(os.path.join(workdir, p) for p in os.get_exec_path(run_env))
        found = os.path.join(workdir, cmd) if os.sep in cmd else shutil.which(cmd, path=path)
        if not found:
            return None  # the spawn fails on the command itself
        fd = os.open(found, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            head = os.read(fd, _SHEBANG_MAX) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        finally:
            os.close(fd)
        line, newline, _rest = head.partition(b"\n")
        interp, *rest = (os.fsdecode(w) for w in
                         re.split(rb"[ \t]+", line[2:].strip(b" \t"), maxsplit=1))
        arg = rest[0] if rest else ""
        if (not line.startswith(b"#!") or not (newline or len(head) < _SHEBANG_MAX)
                or os.path.basename(interp) != "env"
                or not os.access(os.path.join(workdir, interp), os.X_OK)):
            return None
        want = ""
        if sys.platform.startswith("linux") and not arg.startswith("-S"):
            if not arg or arg.startswith("-") or "=" in arg:
                return None   # options `env` parses, or an assignment: not judged
            want = arg
        for word in () if want else re.split(r"[ \t]+", arg):
            if word.startswith("-S") and len(word) > 2:
                word = word[2:]   # `-Snode`: what follows -S, run together with it
            if not word or word in _ENV_PLAIN_FLAGS:
                continue
            if "=" in word and not word.startswith("-"):
                if word.partition("=")[0] == "PATH":
                    return None
                continue
            if word.startswith("-") or not re.fullmatch(r"[\w.+@%:,/-]+", word):
                return None
            want = word
            break
        if not want:
            return None   # no command: `env` runs the script itself, or prints its environment
        there = (os.path.exists(os.path.join(workdir, want)) if "/" in want
                 else shutil.which(want, path=path) is not None)
        return None if there else want
    except (OSError, ValueError):
        return None


# Two additions for the Do builder (#537), documented here rather than in the docstring
# below (sibling #533 owns that prose). Both leave a call site that does not use them
# exactly as it was:
#   * ``prompt`` may be a callable of the attempt number (1, 2, …), asked for attempt N's
#     prompt immediately before attempt N is spawned. A retried leaf is re-invoked over
#     whatever its dead predecessor left, and only the caller knows what that is and how
#     its leaf should read it. A plain string is sent unchanged on every attempt.
#   * When the settled record cannot be written, the write's OSError is still raised, now
#     FROM the leaf's own final failure (``__cause__``), so a caller whose contract is that
#     the leaf's failure reaches the flow (Do, #286) can still re-raise it.
def _invoke_leaf_resilient(
    leaf: LeafConfig,
    workdir: Path,
    prompt: str | collections.abc.Callable[[int], str],
    *,
    error_log: Path,
    attempts: int = 3,
    backoff: float = 4.0,
    harvest: _LeafHarvest | None = None,
    **kw,
) -> Exception | None:
    """Run a headless reviewer/advisory leaf with bounded retry + error capture (#138).

    A transient-infra death (:attr:`LeafError.transient`) is retried with exponential
    backoff: a non-zero exit before the leaf emitted any work, where no report says why (a
    rate limit, a 5xx or a network blip at invocation), or one whose main session ended on
    the CLI's own report of a cause the vendor marks transient (a lost connection, an
    overload or 5xx, a passing rate-limit rejection) however much work came first — not a
    reviewer that read the diff and couldn't decide. Every other failure is substantive and
    not retried: a leaf that worked and then failed on its own account, one a **signal**
    killed (#510), one whose stream says the account's usage limit is refusing requests (a
    spent subscription window, which refuses every attempt until it resets), or a
    non-LeafError (e.g. command not found). A retry is a fresh re-invoke of the whole leaf,
    not a resume of its session. Each failed attempt's captured stderr
    tail is written to ``error_log`` AS IT HAPPENS (#540), so the bundle carries
    recoverable error text, not just an exit code, from the moment there is any — and a
    run killed inside the retry loop leaves a post-mortem instead of nothing at all. The
    record is settled (:func:`state.settled_record`) only when the attempts are spent;
    until then it carries no settlement marker, so every reader treats it exactly as it
    treats an absent log and the leaf is re-run rather than retired. Returns ``None`` on
    success, else the final exception (a :class:`LeafError` exposes ``.transient``).

    The unfinished state's whole lifetime is inside this function: the loop ends either by
    failing, which settles the records, or by succeeding, which discards them — so no
    caller ever has to know about it.

    ``harvest`` (#541) is the :class:`_LeafHarvest` that owns the artifact path the leaf
    writes to. Every attempt runs in the SAME workdir, so a file a dying attempt left there
    is still sitting at that path when the next attempt starts — and the caller's
    ``if produced.exists()`` could not tell whose work it was. The owner is therefore told
    of each death as it happens (``withdraw``): it takes the dead attempt's file OFF the
    path and returns it quoted, as part of that attempt's record, so nothing is destroyed
    and nothing can be re-attributed. Passing no owner leaves this function byte-identical
    to #540 — a caller with no artifact of its own (a direct test drive) has nothing to own.

    Every attempt also runs under memory telemetry when its spawn is memory-capped:
    the ``*.memory.jsonl`` twin of ``error_log`` (`_memory_log_for`), cleared here
    under the same staleness rule, each attempt's samples separated by its ``spawn``
    record."""
    error_log.unlink(missing_ok=True)  # clear any stale tail from a prior cycle run
    memory_log = _memory_log_for(error_log)
    if memory_log is not None:
        memory_log.unlink(missing_ok=True)
        kw.setdefault("memory_log", memory_log)
    records: list[str] = []
    last: Exception | None = None
    # An `on_event` observer that keeps state (`_BashSandboxProbe`) starts each attempt
    # empty (#934): a retry is a fresh invocation, so what it reads must be the live
    # attempt's stream alone, never a dead predecessor's.
    reset = getattr(kw.get("on_event"), "reset", None)
    for attempt in range(1, attempts + 1):
        # A pooled Check leaf whose round was cancelled (#1043) spawns nothing more: it
        # unwinds as an interruption, its record (none yet, or the UNSETTLED one flushed
        # below) left for #369 to re-run it. A no-op outside the concurrent Check pool.
        progress.raise_if_cancelled(str(kw.get("label") or workdir.name))
        if callable(reset):
            reset()
        try:
            _invoke(leaf, workdir, prompt(attempt) if callable(prompt) else prompt, **kw)
            # Success — leave no error log behind, as before (#138). Now that a failed
            # attempt flushes its record as it happens (#540), "no error log" has to be
            # RESTORED on the retry that recovers: an unfinished record left beside a
            # produced artifact would describe a leaf that has since succeeded. Suppressed
            # like the flush itself — a leaf that worked must not be turned into a failure
            # by the cleanup of its own post-mortem.
            #
            # The dead attempts' account is handed to the artifact's owner FIRST (#541):
            # the log is about to go, and the owner is the one that knows whether the
            # operator is about to be told "no artifact was produced" — the one case in
            # which that account (including what a dead attempt left at the artifact path)
            # must go back into the bundle rather than vanish with the log.
            if harvest is not None:
                harvest.leaf_succeeded("".join(records))
            with contextlib.suppress(OSError):
                error_log.unlink(missing_ok=True)
            return None
        except Exception as exc:  # noqa: BLE001 — a failed leaf must never crash the cycle
            last = exc
            records.append(_format_leaf_attempt(exc, attempt))
            # …and whatever this attempt left at the artifact path, taken off it and quoted
            # into the same record (#541) — BEFORE the stop rule below, so the last attempt's
            # residue is preserved exactly like every earlier one's.
            if harvest is not None:
                records.append(harvest.withdraw(attempt))
            transient = getattr(exc, "transient", False)
            if not transient or attempt == attempts:
                break
            # This attempt's account, on disk BEFORE the next one starts (#540) and
            # UNSETTLED — the only write used to be the one after the loop, so a run killed
            # mid-retry lost every attempt's account and a leaf observing the bundle during
            # attempt 2 found nothing about attempt 1.
            _flush_attempt_records(error_log, records)
            delay = backoff * (2 ** (attempt - 1))
            # `line_prefix`: in the concurrent Check pool (#1043) the leaf's `[<id>] `, the
            # only name the line has there (`workdir` is a temp dir); "" anywhere else.
            print(f"{progress.line_prefix()}leaves: {workdir.name} — leaf exited "
                  f"{getattr(exc, 'returncode', '?')} on transient infra (before emitting "
                  "any work, or on its own report of a transient API error); retry "
                  f"{attempt}/{attempts - 1} in {delay:.0f}s", file=sys.stderr)
            # In the concurrent Check pool (#1043) the backoff waits on the round's cancel
            # event, so a cancelled leaf unwinds now, not after the delay; the next
            # attempt's check above raises. Outside it, the same `time.sleep` as before.
            cancel = progress.current_cancel()
            if cancel is None:
                time.sleep(delay)
            else:
                cancel.wait(delay)
    # The attempts are spent: the same records, now SETTLED — which is what makes the log
    # read as "the leaf ran and FAILED" (state.leaf_ran_and_failed). Raises exactly as the
    # single write it replaces did: a bundle that cannot hold its own error log is not a
    # failure this wrapper may swallow.
    try:
        _replace_record(error_log, state.settled_record("".join(records)))
    except OSError as exc:
        raise exc from last  # the same OSError; the leaf's failure rides along (#537)
    return last


# What a preserved account ends with when the leaf itself went on to exit 0 (#541). Prose
# for whoever opens the file, never a discriminator: it carries NO settlement marker, so
# `state.leaf_ran_and_failed` reads False and every reader treats the log exactly as it
# treats an absent one — the leaf may be re-run, which is precisely the remedy here.
_WITHDRAWN_TRAILER = ("----- the leaf then exited 0, but nothing of ITS OWN could be filed; "
                      "the records above are the attempts that died before it -----")

# How much of a withdrawn residue is QUOTED into the bundle's error log: this many reads
# from each end, each bounded to `_RESIDUE_READ` bytes, with an elision line between them.
# A residue is a whole review artifact and `*.error.log` is a TRACKED bundle file, so
# quoting it whole put a measured 9.6 MB into project history for one 3.2 MB artifact that
# died transiently three times (#541 review). Bounded exactly like the channel it rides
# beside — `progress.py`'s `err_tail = deque(maxlen=200)`, the same attempt's stderr tail.
# Head AND tail, because a truncated verdict says the most at both ends: what it was
# reviewing, and where it was cut off. The read is bounded too, not just the line count: an
# artifact need not contain a single newline, and one 3 MB "line" is one 3 MB string.
_RESIDUE_LINES = 100
_RESIDUE_READ = 1000


class _Residue(NamedTuple):
    """A file a dead attempt left at the artifact path, as the harness last saw it (#541).

    ``attempt`` is the one whose record already quoted it, so a LATER withdrawal that finds
    the very same file can say "nothing new" instead of quoting it again under its own name.
    ``digest`` covers every byte, or is ``None`` when the residue could not be read — which
    no longer condemns the path, because the identity it is filed under settles ownership
    on its own (:func:`_residue_identity`).
    """

    attempt: int
    digest: str | None


class _LeafHarvest:
    """The ONE owner of the artifact path a retried leaf writes to (#541).

    All three harvest sites — the Check reviewer, a Check advisory leaf, a plan advisory
    leaf — used to end with the same hand-copied test: ``if produced.exists(): copy2(...)``,
    else a placeholder. That test knows nothing about WHICH attempt wrote the file, and every
    attempt runs in the same sandbox — so a truncated verdict left behind by an attempt that
    then died transiently was copied out as the output of the attempt that exited 0
    afterwards. The engine's rule is the opposite one: no evidence must never be
    filed as a verdict (``engine/README.md`` §The two gate shapes that matter — "a gate
    never turns 'no evidence' into a verdict"). Copying it in three places is what let
    a fix land at two sites and leave the third wrong, so the mechanism lives here once and
    the sites hold only what genuinely differs — the paths and their own §6 prose.

    Two moments, both driven by :func:`_invoke_leaf_resilient`:

    * :meth:`withdraw`, as each attempt dies — the file that attempt left is taken OFF the
      path and returned quoted, so it lands in the bundle's ``*.error.log`` as that
      attempt's account instead of being silently deleted (a real verdict must not be
      destroyed while the operator is told none was produced) and can never be read as a
      later attempt's work. If it cannot be withdrawn, the path is UN-OWNED from then on;
      that state is carried forward rather than ending the run — the leaf keeps every
      attempt the shipped stop rule gives it, and the refusal is paid at the harvest.
    * :meth:`run`, around the whole loop — on a failure the site's placeholder, on success
      the harvest itself: the live attempt's own file, or nothing at all. An un-owned path
      is settled by IDENTITY there (:meth:`_live_attempt_took_the_path`), not refused on
      sight: a residue that could not be unlinked can still have been overwritten by the
      attempt that exited 0, and that file is its verdict.

    Every residue it could not remove is remembered by :func:`_residue_identity`, which is
    what makes both of those exact rather than heuristic: the same file is recognised on a
    later attempt's death (quoted once, not once per attempt) and at the harvest (refused),
    while a file that has been written since is recognised as the live attempt's work
    whether or not its bytes differ.
    """

    def __init__(self, *, produced: Path, dest: Path,
                 unavailable: Callable[[str, str], None],
                 empty_reason: str, failed_reason: str = "leaf failed",
                 explain: Callable[[Exception | None], tuple[str, str] | None]
                 | None = None) -> None:
        self.produced = produced          # where the leaf writes, inside its sandbox
        self.dest = dest                  # where a HARVESTED artifact lands, in the bundle
        self._unavailable = unavailable   # the site's §6 placeholder: (reason, failure)
        self._empty_reason = empty_reason
        self._failed_reason = failed_reason
        # A site's own, more specific account of a run that files nothing — given the
        # final exception, or None when the live attempt exited 0 and wrote nothing — as
        # ``(reason, failure)``, or None to keep the generic one. All three sites pass the
        # same one, :func:`_sandbox_account` (#526, #934: a vendor sandbox that could not
        # start). It never decides WHETHER an artifact is filed, only how a placeholder
        # explains why none was.
        self._explain = explain
        self._unowned: str | None = None  # why the path can no longer be attributed
        # What was left ON the path and could not be withdrawn, by filesystem identity.
        self._residues: dict[tuple[int, ...], _Residue] = {}
        self._unidentified = False        # …and whether one could not even be `stat`-ed
        self._account = ""                # the dead attempts' records, once the leaf exits 0
        self._error_log: Path | None = None

    def run(self, leaf: LeafConfig, workdir: Path, prompt: str, *,
            error_log: Path, **kw) -> bool:
        """Run the leaf under the retry loop, then file ONLY the live attempt's artifact.

        Never raises for a leaf that merely failed: every path here ends in either a
        harvested artifact or the site's §6 placeholder, exactly as the three sites did
        by hand. Returns whether it filed the live attempt's artifact — False means the
        placeholder is what the bundle holds."""
        self._error_log = error_log
        err = _invoke_leaf_resilient(leaf, workdir, prompt, error_log=error_log,
                                     harvest=self, **kw)
        if err is not None:
            self._unavailable(*(self._explained(err)
                                or (f"{self._failed_reason}: {err}", _failure_class(err))))
            return False
        # The live attempt exited 0. Anything at the path is ITS work — each dead attempt's
        # file was withdrawn as that attempt died — UNLESS a withdrawal was refused and what
        # is there is still that dead attempt's file, which nothing may be filed from.
        if not self.produced.exists():
            self._degrade(*(self._explained(None)
                            or (self._empty_reason, _FAIL_SUBSTANTIVE)))
        elif self._unowned is not None and not self._live_attempt_took_the_path():
            self._degrade(self._unowned, _FAIL_UNOWNED)
        else:
            shutil.copy2(self.produced, self.dest)
            return True
        return False

    def _explained(self, err: Exception | None) -> tuple[str, str] | None:
        """The site's own account of a run that filed nothing, when it has one."""
        return self._explain(err) if self._explain is not None else None

    def withdraw(self, attempt: int) -> str:
        """Take the just-dead ``attempt``'s artifact off the path, quoted into its record.

        Returns that attempt's record block for the retry loop's account — ``""`` when the
        attempt left nothing, which is the ordinary shape. The text is embedded through
        :func:`state.neutralize_leaf_text` for the same reason the stderr tail is (#540):
        it is the leaf's own text landing in the harness's account of the leaf's own run.

        A residue an earlier withdrawal already quoted and could NOT remove is recognised
        before it is read (#541 review). It is still sitting at the path when the next
        attempt dies, and that attempt never wrote it: quoting it again would file the same
        text under a second attempt's name — "no notion of which attempt wrote it", one
        level down, inside the fix for it — and would re-read and re-digest a whole artifact
        once per attempt.
        """
        try:
            ident = _residue_identity(self.produced)
        except FileNotFoundError:
            return ""                       # the ordinary shape: it wrote nothing
        except OSError as exc:              # something is there that cannot even be named
            self._disown(f"could not be examined ({exc})")
            return self._record(attempt, f"(the residue could not be examined) {exc}")
        known = self._residues.get(ident)
        if known is not None:
            return self._unchanged(attempt, known.attempt)
        try:
            text, digest = _read_residue(self.produced)
        except FileNotFoundError:
            return ""                       # it went away between the stat and the read
        except OSError as exc:              # there IS something there, and it is unreadable
            # NOT unlinked: what could not be quoted must not be destroyed either — that is
            # the same loss, with the account missing too. Its identity is recorded, so an
            # attempt that writes over it is still recognisable as having done so.
            self._disown(f"could not be read ({exc})", ident, _Residue(attempt, None))
            return self._record(attempt, f"(the residue could not be read) {exc}")
        try:
            self.produced.unlink()
        except OSError as exc:
            # Carry the un-owned state forward instead of ending the run (the residue is
            # already quoted by now): the retry contract is the shipped stop rule's alone,
            # and the harvest below refuses this path rather than filing a file it cannot
            # attribute. A bundle whose writes are failing loses no attempt over it.
            self._disown(f"could not be removed ({exc})", ident, _Residue(attempt, digest))
        return self._record(attempt, state.neutralize_leaf_text(text))

    def leaf_succeeded(self, account: str) -> None:
        """Keep the dead attempts' records: the successful attempt is about to clear the
        error log (#540), and they are needed back only if the harvest files nothing."""
        self._account = account

    def _live_attempt_took_the_path(self) -> bool:
        """Is the file at the path provably NOT one of the residues we failed to withdraw?

        ``unlink()`` needs write permission on the DIRECTORY; ``open(path, "w")`` needs it
        only on the FILE — so a residue this harness could not take off the path can still
        be overwritten by the attempt that goes on to exit 0, and what is there is then that
        attempt's own complete verdict. Refusing THAT would destroy a live verdict in order
        to protect against a dead one, in a bundle that then says no artifact was produced:
        the same destruction this class exists to prevent, aimed the other way.

        Settled by IDENTITY (#541 review), because content cannot settle it in either
        direction: a deterministic leaf that re-writes the same verdict on its next attempt
        produces bytes IDENTICAL to the residue, and a residue that could never be READ has
        no bytes to compare at all — both were refused, and both were live verdicts. Any
        write moves ``st_mtime_ns``; an atomic ``os.replace`` moves ``st_ino`` too. The
        digest is then a second chance in the other direction, for a filesystem whose
        timestamps are too coarse to have moved: the same identity carrying DIFFERENT bytes
        is still a rewrite. Only "the same file, unchanged" is refused.

        Conservative in the two cases it cannot settle: a residue that could not even be
        ``stat``-ed was never filed under an identity, and a path that cannot be examined
        NOW cannot be attributed either — both stay un-owned whatever is on them.
        """
        if self._unidentified:
            return False
        try:
            ident = _residue_identity(self.produced)
        except OSError:
            return False
        known = self._residues.get(ident)
        if known is None:
            return True    # written since the last withdrawal, and only the leaf writes here
        now = _artifact_digest(self.produced)
        return known.digest is not None and now is not None and now != known.digest

    def _degrade(self, reason: str, failure: str) -> None:
        """No artifact filed: preserve the dead attempts' account, then the §6 placeholder."""
        self._preserve()
        self._unavailable(reason, failure)

    def _preserve(self) -> None:
        """Put the dead attempts' account — including whatever they left at the artifact
        path — back in the bundle's ``*.error.log``.

        Only ever on the degrade path, and only for a run that HAD dead attempts: the
        operator is about to be told no artifact was produced, so the one text that could
        have been one must not be the thing this cycle deleted. A leaf whose own artifact
        IS filed still leaves no error log behind (#540) — nothing to explain there.

        Best-effort, like the mid-retry flush it mirrors: a bundle that cannot take the
        write still gets its placeholder, since failing here would turn a leaf that merely
        produced nothing into a crashed Check beat."""
        if not self._account or self._error_log is None:
            return
        try:
            _replace_record(self._error_log, self._account + _WITHDRAWN_TRAILER + "\n")
        except OSError as exc:
            print(f"leaves: could not preserve the dead attempts' account in "
                  f"{self._error_log.name} ({exc}); the placeholder below is all that is "
                  "left of them", file=sys.stderr)

    def _disown(self, why: str, ident: tuple[int, ...] | None = None,
                residue: _Residue | None = None) -> None:
        """Mark the path un-ownable, remembering WHICH file is on it.

        Nothing may be filed from it unless a later attempt provably wrote there, which is
        what ``ident`` is kept for — including for a residue that could not be READ, whose
        identity is knowable even when its bytes are not. Only a residue that could not be
        ``stat``-ed at all leaves nothing to settle by.
        """
        self._unowned = (
            f"the leaf exited 0, but {self.produced.name} could not be attributed to it: "
            f"a dead attempt's file was still there and {why}")
        if ident is None or residue is None:
            self._unidentified = True
        else:
            self._residues[ident] = residue

    def _record(self, attempt: int, body: str) -> str:
        return (f"----- attempt {attempt} — what it left at {self.produced.name} "
                f"(withdrawn: it is NOT a later attempt's work) -----\n{body}\n\n")

    def _unchanged(self, attempt: int, owner: int) -> str:
        """``attempt`` left nothing new — the file on the path is still the one attempt
        ``owner``'s record quoted, and could not be removed then either."""
        return (f"----- attempt {attempt} — nothing new at {self.produced.name}: attempt "
                f"{owner}'s residue is still there, un-withdrawn and quoted above "
                f"-----\n\n")


def _read_residue(path: Path) -> tuple[str, str]:
    """What a dead attempt left at ``path``: BOUNDED text to quote, and a digest of ALL of it.

    Two jobs, one read, because the two answers must describe the same bytes. The text goes
    into a tracked bundle file, so it is capped head/tail with an elision line
    (:data:`_RESIDUE_LINES`); the digest covers every byte, so a later attempt that
    overwrites this residue IN PLACE is still recognisable as having done so
    (:meth:`_LeafHarvest._live_attempt_took_the_path`) even on a filesystem whose
    timestamps are too coarse to have moved, and even when the quote elided most of it.

    Raises ``OSError`` — ``FileNotFoundError`` when the attempt left nothing at all; the
    caller decides what an unreadable residue means.
    """
    digest = hashlib.sha256()
    head: list[str] = []
    tail: deque[str] = deque(maxlen=_RESIDUE_LINES)
    elided = 0
    with path.open("rb") as fh:
        # readline(limit), not iteration: consecutive calls still cover every byte (so the
        # digest is of the whole file), but no single read — hence no single line — can be
        # larger than the bound.
        while chunk := fh.readline(_RESIDUE_READ):
            digest.update(chunk)
            line = chunk.decode("utf-8", "replace").rstrip("\n")
            if len(head) < _RESIDUE_LINES:
                head.append(line)
                continue
            if len(tail) == _RESIDUE_LINES:
                elided += 1
            tail.append(line)
    middle = ([f"----- … {elided} line(s) elided: the residue is quoted head and tail only, "
               "bounded like the stderr tail beside it -----"] if elided else [])
    return "\n".join(head + middle + list(tail)), digest.hexdigest()


def _residue_identity(path: Path) -> tuple[int, ...]:
    """WHICH file is at ``path`` right now, as the filesystem sees it (#541 review).

    The one question :class:`_LeafHarvest` has to answer about a residue it could not
    remove — "is this still it?" — and content cannot answer it. A leaf that re-writes the
    same verdict deterministically leaves bytes identical to the residue's, and a residue
    that could not be READ has no bytes to compare at all; both were read as "unchanged"
    and cost a live verdict. ``st_mtime_ns`` moves on any write, ``st_ino`` on an atomic
    ``os.replace``, and both are knowable for a file this process cannot open. ``st_dev``
    (an inode number is only unique within a filesystem), ``st_size`` and ``st_ctime_ns``
    cost nothing and narrow the one remaining coincidence — an in-place rewrite a
    coarse-granularity clock did not separate — which the digest then covers.

    Raises ``OSError`` — ``FileNotFoundError`` when nothing is there at all.
    """
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _artifact_digest(path: Path) -> str | None:
    """A digest of everything at ``path``, or ``None`` when nothing readable is there.

    It answers exactly one question (#541 review): is this still the file a dead attempt
    left, or has the attempt that exited 0 written over it?
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(65536):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _flush_attempt_records(error_log: Path, records: list[str]) -> None:
    """Persist the attempts so far as an UNFINISHED record (#540) — best-effort.

    Best-effort by decision, not by omission: a flush that fails (a read-only bundle dir,
    ENOSPC) must NOT end a run the shipped stop rule would have kept going — attempt count,
    the transient rule and the backoff schedule are unchanged by this write. The records
    stay in hand, so the loop's final write still persists them: strictly no worse than
    before, when nothing reached disk until then.
    """
    try:
        _replace_record(error_log, state.unfinished_record("".join(records)))
    except OSError as exc:
        print(f"leaves: could not flush the attempt record to {error_log.name} ({exc}); "
              "it will be written when the retry loop ends", file=sys.stderr)


def _replace_record(error_log: Path, text: str) -> None:
    """Put ``text`` in ``error_log`` in ONE step — a sibling temp file, then ``os.replace``.

    ``Path.write_text`` is open(O_TRUNC) → write → close, so a write that dies part-way
    (ENOSPC, RLIMIT_FSIZE, a killed run) leaves the log 0-byte or truncated. For these
    records a truncated file is not merely incomplete, it says something else: it has lost
    whatever the complete record said about the leaf, and the previous complete record it
    overwrote is gone with it — so the mid-retry post-mortem this function exists to
    guarantee would be destroyed by the very next flush that fails. Replacing the file
    whole means a failed write leaves the last good record exactly where it was, and a
    reader never sees a half-written one. The temp is removed on failure so a partial
    sibling is never left in the bundle.
    """
    tmp = error_log.with_name(f".{error_log.name}.partial")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, error_log)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _format_leaf_attempt(exc: Exception, attempt: int) -> str:
    """One attempt's record for the error log: the captured stderr tail, or the
    exception text when nothing was captured (e.g. command not found).

    The tail is embedded through :func:`state.neutralize_leaf_text` (#540): it is the
    leaf's own text landing in the harness's account of the leaf's own run, so a
    marker-shaped line out of the leaf's mouth must not be able to say "this leaf spent
    its attempts" on the harness's behalf."""
    tail = (getattr(exc, "output", "") or "").strip()
    rc = getattr(exc, "returncode", "?")
    body = (state.neutralize_leaf_text(tail) if tail
            else f"(no output captured) {type(exc).__name__}: {exc}")
    return f"----- attempt {attempt} — exit {rc} -----\n{body}\n\n"


# ----------------------------------------------------------------------------
# Workspace admission for the INTERACTIVE leaves (issue #494).
#
# Every directory the harness INSTRUCTS a leaf to read must be admitted to that leaf's
# workspace BY THE HARNESS, through the family's grounding flag. The headless half
# already does it — ``_do_build_command`` for the builder's worktree and bundle dir,
# ``_run_review_sandboxed`` for the reviewer's resolved target, both advisories — but the
# six interactive spawns (Plan single/batch, sign-off single/batch, Act, publish) passed no
# ``extra_argv`` at all, while their prompts point straight at the target checkout
# (``_plan_prompt``'s citation line, planner.md.jinja, publisher.md.jinja). Their cwd is
# ``cfg.root``, so that checkout sat OUTSIDE the workspace: the human was asked to
# approve the same out-of-workspace read every session, and could not make the approval
# stick — a hand-granted rule lives in the operator's untracked
# ``.claude/settings.local.json``, which a lane worktree never materializes and
# ``--setting-sources project`` (families.py:100-102) drops by design. The spawn's argv
# is the durable channel, and the one the headless half already uses.
#
# The set is DERIVED, never guessed, and both edges of the confinement doctrine bind:
# under-admission asks the human for a decision that cannot take effect, on the one band
# that cannot be retried unattended; over-admission hands a leaf reach the configuration
# never granted (:func:`_plan_fallback_target` refuses exactly that). So there are TWO
# grants, and which one a call site may use is a property of its ROLE:
#
#   :func:`_bundle_grant` — sign-off (single/batch), Act. Strictly the
#       checkouts the bundles THIS session is about resolve to. A session that HAS a
#       bundle whose checkout does not resolve admits nothing; it must never widen to
#       the instance's other, unrelated targets — that is over-admission for a session
#       that already knows what it is about. (Publish resolves its checkout by the same
#       rule, but is admitted to a no-remote copy of it or to nothing, never the
#       checkout itself: :func:`run_publish`, issue #932.)
#   :func:`_plan_grant`   — Plan (single/batch) ONLY. The same resolution, falling back
#       to the instance's KNOWN targets when nothing resolves — which pre-brief is the
#       normal case, and is the whole of the question "what may the planner read before
#       a brief exists to name a repo".
# ----------------------------------------------------------------------------
def _primary_checkout(d: Path, cfg: Config) -> Path | None:
    """The primary target checkout bundle ``d``'s brief names, or ``None``.

    Resolved the way :func:`_plan_fallback_target` resolves it (``publish._resolve_target``
    → ``publish._checkout_path``, guarded) — deliberately NOT :func:`_reviewer_target`,
    which the interactive band must not reuse: it prefers ``worktree.path()``, and these
    leaves run SERIALLY, so ``lane.current()`` is ``None`` (lane.py:26-28) and
    ``worktree._wt_dir`` (worktree.py:107-112) names the *unsuffixed* ``<name>.pdca-wt``
    — a harness-owned tree left at whatever commit its last user built, owned by no
    bundle, and not the checkout the human has open in front of them.
    :func:`_reviewer_target` also ``git fetch``es for a grounding freshness these leaves
    do not need, against the human's own checkout, on every spawn.

    Best-effort, like every other grounding resolution here: no brief yet, an
    unresolvable target field, or a checkout that is not a directory on this disk ⇒
    ``None``, contributing nothing. The grant is never faked or guessed.
    """
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    try:
        repo_spec, _base, _slug = publish._resolve_target(d)
        if not repo_spec:
            return None
        p = publish._checkout_path(cfg, repo_spec)
    except Exception:  # noqa: BLE001 — admission is best-effort, never fatal
        return None
    return p if p.is_dir() else None


def _bundle_targets(bundles: list[Path], cfg: Config) -> list[Path]:
    """The primary checkouts ``bundles`` resolve to: deduped, in encounter order,
    existing directories only. The whole admission set for a session that HAS bundles."""
    dirs: list[Path] = []
    for d in bundles:
        p = _primary_checkout(d, cfg)
        if p is not None and p not in dirs:
            dirs.append(p)
    return dirs


def _known_targets(cfg: Config) -> list[Path]:
    """The instance's KNOWN target checkouts — Plan's fallback, and Plan's alone.

    ``[publisher.checkouts]`` — read through the same ``publish._checkout_path``, so a
    relative entry resolves against the project root exactly as publish resolves it —
    union the distinct primaries the instance's EXISTING briefs resolve to, active and
    archived. Every element is therefore a directory the configuration or an artifact
    already on disk names: it never derives a repo from the tracker URL, never guesses a
    sibling that no brief mentions, and never admits a parent.
    """
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    out: list[Path] = []
    for spec in sorted(cfg.repo_checkouts):
        try:
            p = publish._checkout_path(cfg, spec)
        except Exception:  # noqa: BLE001 — one bad mapping must not cost the others
            continue
        if p.is_dir() and p not in out:
            out.append(p)
    for b in hold.unheld(sorted(cfg.bundle_root.glob("issue_*"))   # not a held one, #1127
                         + sorted(cfg.bundle_root.glob("completed/issue_*"))):
        p = _primary_checkout(b, cfg)
        if p is not None and p not in out:
            out.append(p)
    return out


def _grant_argv(dirs: list[Path], profile: families.FamilyProfile) -> list[str]:
    """``dirs`` as ``extra_argv`` for a spawn, shaped on the reviewer's own grant in
    :func:`_run_review_sandboxed`: the flag is emitted ONLY when the family has one. A
    family with no grounding mechanism (``generic``, families.py:44/:126) is spawned
    byte-identically to before this existed — the grant is skipped, not faked with a flag
    the CLI does not have."""
    if not profile.grounding_flag:
        return []
    extra: list[str] = []
    for p in dirs:
        extra += [profile.grounding_flag, str(p)]
    return extra


def _bundle_grant(bundles: list[Path], cfg: Config,
                  profile: families.FamilyProfile) -> list[str]:
    """Admission for a session that is ABOUT bundles — sign-off (single/batch), Act:
    exactly what those bundles' briefs resolve to, and nothing else. (The publisher is
    about a bundle too, but is admitted to a no-remote copy, :func:`run_publish`.)

    No fallback, deliberately: when this session's own bundle names a repo that is not
    checked out here, the honest grant is none. Widening to the instance's other targets
    would hand a sign-off session reach over repos its bundle has nothing to do with.
    """
    return _grant_argv(_bundle_targets(bundles, cfg), profile)


def _plan_grant(bundles: list[Path], cfg: Config,
                profile: families.FamilyProfile) -> list[str]:
    """Admission for the Plan leaf, the one session with no brief to resolve from.

    ``do_plan`` runs on an UNPLANNED bundle and :func:`do_plan_batch`'s CSV/default path
    picks its ids MID-session, so there is usually nothing to resolve — the set is then
    the instance's known targets (:func:`_known_targets`). A re-plan over a bundle that
    DOES carry a brief resolves like any other session and stays at its own checkout.
    """
    return _grant_argv(_bundle_targets(bundles, cfg) or _known_targets(cfg), profile)


# ----------------------------------------------------------------------------
# Notes-fetch (issue #65): retrieve a bundle's tracker thread before the Plan beat.
# ----------------------------------------------------------------------------
def ensure_notes(cfg: Config, d: Path) -> None:
    """Run the configured ``[tracker].notes_cmd`` to seed ``d/notes.json`` if it is absent.

    The command (a ``.format(id=)`` shell template) is the project's tracker-scrape tooling;
    it runs with ``$PDCA_BUNDLE`` set to the bundle dir and is responsible for writing
    ``notes.json`` there. So the Plan leaf can read the thread without the operator
    pre-scraping by hand. Best-effort: no command configured, notes already present, or a
    failing fetch are all non-fatal — Plan then falls back to the CSV / asking the human.
    """
    if not cfg.notes_cmd or (d / "notes.json").exists():
        return
    d.mkdir(parents=True, exist_ok=True)
    issue_id = d.name.removeprefix("issue_")
    cmd = cfg.notes_cmd.format(id=issue_id)
    env = {**os.environ, "PDCA_BUNDLE": str(d)}
    try:
        rc, _, _ = progress.run_with_heartbeat(
            cmd, cwd=cfg.root, shell=True, env=env, capture=True,
            label=f"fetch notes {d.name}")
    except Exception as exc:  # noqa: BLE001 — a failed scrape must not break Plan
        print(f"leaves: notes fetch for {d.name} failed ({exc}); "
              "Plan will fall back to the CSV / human", file=sys.stderr)
        return
    if rc != 0 or not (d / "notes.json").exists():
        print(f"leaves: notes fetch for {d.name} produced no notes.json (rc {rc}); "
              "Plan will fall back to the CSV / human", file=sys.stderr)


# ----------------------------------------------------------------------------
# Leaf 0 — Plan (planner, interactive): human feeds documents → writes brief.md.
# ----------------------------------------------------------------------------
def do_plan(d: Path, cfg: Config, csv: str | None = None) -> None:
    d.mkdir(parents=True, exist_ok=True)
    sources.seed(cfg, d)  # seed notes.json + sources/ from the configured providers (#65/#102)
    # The seed above can be what FIRST writes notes.json — including a tracker item
    # already settled in-issue (#302 review). Re-check AFTER seeding: a RESOLVED bundle
    # is terminal, and invoking the planner would author a brief that overrides the
    # marker, letting a settled ticket be built and published.
    if state.state(d) == state.RESOLVED:
        print(f"leaves: {d.name} — tracker item is resolved (notes.json `resolved`); "
              "skipping Plan (terminal, #302)", file=sys.stderr)
        return
    # Snapshot the WHOLE bundle root, not just `d`, before the session (#480). A
    # single-bundle session can `pdca split <id> --accept` mid-session: that writes
    # authored briefs into new child bundles this call was never handed, and can mark
    # `d` itself terminal (a split parent). Reviewing only `d` afterwards either
    # reviews a superseded parent brief on a closed bundle or, once the parent has no
    # brief, reviews nothing at all — the children never get a look. Matches
    # `do_plan_batch`'s pre-session snapshot (`:1073-1075`) so both paths select the
    # same way (`_fresh_plan_briefs`).
    briefed_before = _brief_snapshot(cfg)
    if cfg.planner.mode == "command":
        # The session's exit contract (#331): register the bundle + role so /handoff
        # and the Stop hook can verify the brief (structure + dependency probe).
        with handoff.session(cfg, "planner", [d]) as henv:
            # Admit what this session is told to read (#494). Pre-brief nothing resolves
            # from `d`, so this is the instance's known target set; a re-plan over an
            # existing brief resolves to that bundle's own checkout.
            _invoke(cfg.planner, cfg.root, _plan_prompt(cfg, csv, d), cfg=cfg,
                    env=henv or None,
                    extra_argv=_plan_grant([d], cfg, cfg.profile(cfg.planner)))
    else:
        _stub_plan(d, cfg)
    # #301, extended to cover what the session actually produced (#480): review every
    # bundle it authored or rewrote, not just `d` — `run_plan_advisory_batch` itself
    # skips a terminal (`close-disposition`) bundle and a placeholder brief.
    run_plan_advisory_batch(cfg, _fresh_plan_briefs(cfg, briefed_before))


def _split_provenance_note(d: Path) -> str:
    """One sentence of split-child provenance for a prompt, or "" — shared by both (#458).

    The plan and split prompts each tell the model to split an oversized slice, and neither
    said the one thing that stops a split child being re-split over evidence the split
    itself created: a `Conflicts with:` entry naming a SIBLING is scheduling metadata the
    splitter wrote (`split.py:493-499`), not scope this brief acquired.
    ``plan_policy.size_reasons`` now makes that distinction for the DRIVER's advisory, off
    the count ``sizing`` exposes; a model reading the brief in the next Plan session reaches
    its own conclusion first, so the same context has to travel with the prompt or the
    session re-proposes exactly the split the advisory would argue against.

    Presence of the child edge is the right gate HERE, where the advisory's is not: this
    adds context to a brief the model is about to read, and "your `Conflicts with` may be
    inherited — check" is true for every child. It asserts nothing about this brief's score,
    which is what made presence the wrong predicate for the advisory's verdict.
    """
    record = split.read_lineage(d) or {}
    parent = record.get("parent")
    if not isinstance(parent, str) or not parent:
        return ""
    return (
        f"Note: this bundle is itself a split child of #{parent} — a `Conflicts with:` "
        "entry naming one of its own split SIBLINGS is the splitter's ordering metadata "
        "rather than scope this brief acquired (it is excluded from the size score, and "
        "the driver's advisory reports a child that still reads oversized beside one as "
        "driven by inherited/sibling fields), so inherited size is not by itself a reason "
        "to split again — prefer building unless THIS brief's own new scope justifies "
        "another split.\n\n"
    )


def _plan_prompt(cfg: Config, csv: str | None, d: Path) -> str:
    fix_tpl = cfg.templates_dir / "brief.md.tpl"
    geps_tpl = cfg.templates_dir / "design-proposal.md.tpl"
    pointer_tpl = cfg.templates_dir / "plan-pointer.md.tpl"
    issue_id = d.name.removeprefix("issue_")
    tracker_csv = csv or cfg.tracker_export_csv
    notes = d / "notes.json"
    # Source of truth = the tracker row for THIS issue, not a scan of the harness repo.
    src_line = (
        f"The issue is {issue_id} on the {cfg.tracker_system or 'tracker'}"
        + (f" ({cfg.tracker_url}). " if cfg.tracker_url else ". ")
    )
    csv_line = (
        f"Read the row for {issue_id} in the tracker export at '{tracker_csv}' FIRST — "
        "that row (summary / description / steps) is the authoritative statement of what "
        "to brief. " if tracker_csv else
        "Ask the human for the issue's tracker export or details. "
    )
    notes_line = (
        f"If {notes} exists, read it for the full comment thread; if you need the "
        "discussion and it is absent, ask the human to produce it with the project's "
        "tracker-scrape tooling, and stop. "
    )
    sources_line = (
        f"Also read EVERY file under {d / 'sources'} if that directory exists — the Plan "
        "sources (issue #102) compose the bundle's full context there (the tracker JSON, a "
        "linked proposal / ADR / spec, a CSV row); brief from ALL of it, not just one. "
    )
    citation_line = (
        "Cite the root cause against the target source with `git -C <checkout> log/show "
        "-- <file>` plus Read/Grep on the checkout — NEVER `cd <checkout> && git ...` "
        "(it trips a safety prompt; `git -C` is the safe idiom). Do NOT scan THIS harness "
        "repo for issue information — the tracker is the source. "
    )
    return (
        "You are the Plan leaf of a PDCA cycle. " + src_line + csv_line + notes_line
        + sources_line + citation_line
        + f"Together with the human, write brief.md in the bundle directory {d}. Default "
        f"to {fix_tpl} — it fits bug fixes AND ordinary new functionality. Use {geps_tpl} "
        "(a design proposal) ONLY for the exception: a change significant enough to "
        "warrant a proposal (major architecture / API / UX). Not every feature is a "
        f"design proposal — when in doubt use the normal brief. Use {pointer_tpl} when the "
        "plan ALREADY lives in a host artifact (an ADR / proposal / normative spec): the "
        "brief then POINTS at that document (a `Planning artifact:` reference) instead of "
        "restating it. Keep the parsed `- **Label:** value` field shape; resolve the repo + "
        "branch target per INTEGRATION §2; set `Difficulty` (the fix's blast-radius / "
        "cross-file reach, NOT edge-case density) so Do/review routing can key on it. "
        "One bundle = one brief.md. Plan only.\n\n"
        # The split belongs to THIS beat and no later one (#358): Do builds what it is
        # given, and Check can only report that what it built is misshapen. Stated in the
        # runtime prompt as well as agents/planner.md because the role file alone has
        # twice proved insufficient — the prompt the model actually receives is built here.
        # Provenance first, where the bundle has any (#458): the split instruction below is
        # what a child's inherited `Conflicts with` would otherwise be read against.
        + _split_provenance_note(d) +
        "If this slice turns out to be several slices, SPLIT IT IN THIS BEAT — a split "
        "produces briefs, and briefs are yours. Run `pdca split "
        f"{issue_id}` to have the splitter draft a proposal, read it with the human, then "
        f"`pdca split {issue_id} --accept`: that files one tracker issue per child as a "
        "sub-issue of this one and materialises a bundle each. You do not leave the "
        "session to file issues by hand. THE RUN YOU ARE IN then drives the children "
        "(#469): a bundle that reaches `close-disposition = split` while a flow is "
        "driving it has its children read from the split's lineage record and spliced "
        "into the waves AFTER its own — independent ones in parallel, dependent ones "
        "stacked — whatever shape started the run (a CSV-driven batch, an explicit id "
        "list like `pdca flow 500 501`, or a single id). They spend the run's own pass "
        "budget, not a fresh one, and a child whose declared dependency cannot be "
        "resolved is held and named on stderr rather than silently dropped. `--accept` "
        "never promises more than a live run can guarantee (#566): while a run holds this "
        "parent — driving it, or holding it as a recovery seed, from this very session or "
        "from another shell — the line says the run drives the children if it reaches "
        "them, and that it names any it did not when it ends; it prints today's plain "
        "`pdca flow <child-ids>` instruction the rest of the time (standalone, once that "
        "run has ended, or for a child a run already let go). And right before ANY run "
        "ends, it re-checks every split anywhere in its own drive set — including one "
        "accepted from another shell on a bundle it has already walked away from — and "
        "names every child still IN FLIGHT there too, with the command that resumes it "
        "(one an earlier run already finished is passed over in silence; one that is "
        "itself a split is passed over as well, but walked THROUGH to its own). Prefer "
        "fewer, larger children: each costs a full cycle. Before ending the session, "
        f"verify the Plan exit contract with `/handoff {d.name}` — brief structure plus "
        "every backticked External-dependencies token registered in [[doctor.checks]] "
        "with its detect cmd passing. `/handoff` is your self-check; when the session "
        "ends, the driver reports anything still unmet to the human."
    )


def _stub_plan(d: Path, cfg: Config) -> None:
    tpl = cfg.templates_dir / "brief.md.tpl"
    if tpl.exists():
        shutil.copyfile(tpl, d / "brief.md")
        return
    (d / "brief.md").write_text(
        "# Brief — stub\n\n"
        "- **Slug:** stub-issue\n"
        "- **Defect:** stub defect authored by the planner stub.\n"
        "- **Success criterion:** the stub test passes.\n"
        "- **Repo + branch target:** example-repo @ main\n"
        "- **Test file:** test_stub.py\n",
        encoding="utf-8",
    )


def do_plan_batch(cfg: Config, csv: str | None = None, ids: list[str] | None = None) -> None:
    """Batch Plan: ONE interactive session may brief several issues at once.

    Default (``ids is None``): the planner reads the documents/CSV and CHOOSES which issues
    to brief, creating an ``issue_<id>/brief.md`` per chosen issue (``flow.flow_batch``).

    Id-seeded (``ids`` given, issue #65): the planner briefs EACH listed id, reading that
    bundle's ``notes.json`` as the source — so an explicit set seeded from per-bundle notes
    (not a tracker CSV) briefs in one shared session. Each id's notes are fetched first via
    :func:`ensure_notes`; the flow then drives exactly those ids (``flow.flow_ids``).
    """
    cfg.bundle_root.mkdir(parents=True, exist_ok=True)
    # Snapshot the briefed set BY CONTENT HASH so the #301 plan-advisory pass covers
    # exactly the bundles THIS session briefed or REWROTE (#301 review round 5 — a
    # name-only snapshot skipped the review when a rerun session updated an existing
    # brief; unchanged resumptions still skip). An unfilled template copy is NOT
    # briefed (round 2 — the same placeholder semantics as state.state(), #113): the
    # session replaces it with a real brief that must get its plan review.
    briefed_before = _brief_snapshot(cfg)
    for iid in ids or []:
        sources.seed(cfg, cfg.bundle(iid))  # seed notes.json + sources/ per bundle (#65/#102)
    # RESOLVED trackers are terminal and must not enter the Plan session (#302 review):
    # an authored brief deliberately overrides the marker, so a batch planner briefing
    # one would re-open a settled ticket for Do/Check. Ids are filtered up front (the
    # seed just above may be what first resolved them); the CSV/default path — where the
    # planner picks ids MID-session — is guarded after the session below.
    if ids is not None:
        kept = []
        for iid in ids:
            if state.state(cfg.bundle(iid)) == state.RESOLVED:
                print(f"plan: issue_{iid} — tracker item is resolved; excluded from the "
                      "Plan session (terminal, #302)", file=sys.stderr)
            else:
                kept.append(iid)
        if not kept:
            print("plan: every listed issue is resolved — nothing to brief", file=sys.stderr)
            return
        ids = kept
    resolved_before = {b.name for b in cfg.bundle_root.glob("issue_*")
                       if state.state(b) == state.RESOLVED}
    if cfg.planner.mode == "command":
        # On the CSV/default path the planner CHOOSES the ids mid-session, so the per-bundle
        # seed above never ran for them. Snapshot which bundles ALREADY HAD a brief so we can
        # flag any briefed THIS session that the seed never reached — including a brief.md
        # added to a pre-existing UNPLANNED dir, which a dir-name snapshot would miss (#190).
        before = set() if ids else {d.name for d in cfg.bundle_root.glob("issue_*")
                                    if (d / "brief.md").exists()}
        # Exit contract (#331). Id-seeded: register the listed bundles, with
        # require_artifact=False — the prompt documents "leave it UNPLANNED (write no
        # brief.md) and say why" as legitimate, so the reap passes an absent brief and
        # reports a malformed one (#534). CSV/default: the planner picks ids MID-session,
        # so no set can be registered — the session names its work via /handoff.
        seeded = [cfg.bundle(i) for i in (ids or [])]
        with handoff.session(cfg, "planner", seeded,
                             require_artifact=False) as henv:
            # Same admission as the single-bundle Plan (#494): an id-seeded batch is
            # normally UNPLANNED and the CSV/default path has no ids at all, so both
            # fall through to the instance's known targets.
            _invoke(cfg.planner, cfg.root, _plan_batch_prompt(cfg, csv, ids), cfg=cfg,
                    env=henv or None,
                    extra_argv=_plan_grant(seeded, cfg, cfg.profile(cfg.planner)))
        if ids is None:
            _warn_unseeded_briefs(cfg, before)
    else:
        _stub_plan_batch(cfg, ids)
    # RESOLVED rejection runs BEFORE the plan-advisory pass: a brief set aside here no
    # longer exists, so the advisory batch never reviews (or revises against) a brief
    # the resolution guard is about to retract.
    _reject_resolved_briefs(cfg, resolved_before)
    # #301: one advisory pass over the freshly briefed OR rewritten bundles, then ONE
    # revision session if any review found something. No-op unless
    # [[leaves.plan_advisory]] is configured.
    run_plan_advisory_batch(cfg, _fresh_plan_briefs(cfg, briefed_before))


def _reject_resolved_briefs(cfg: Config, resolved_before: set[str]) -> None:
    """Reject a brief the Plan session authored for a bundle that was RESOLVED going in
    (#302 review). On the CSV/default path the planner picks ids MID-session, so the
    up-front id filter cannot protect a resolved tracker; an authored brief would
    override the marker and re-open the settled ticket for Do/Check. The brief is set
    aside (not deleted — the planner's work stays inspectable), loudly, so the bundle
    reads RESOLVED again before the drive set is built.

    Revalidated first (#302 review round 6): the marker is a CACHE of the closure, and
    on this path no up-front id filter ever checked the live tracker — the planner may
    have briefed the item precisely BECAUSE the tracker reopened it. Discarding that
    brief would lock the reopened issue out of every batch run until someone hand-edits
    notes.json. Only the bundles the session actually briefed are checked (one tracker
    call each), never the whole RESOLVED population."""
    for name in sorted(resolved_before):
        b = cfg.bundle_root / name
        bp = b / "brief.md"
        if bp.exists() and state.state(b) != state.RESOLVED:
            if sources.tracker_issue_reopened(cfg, name.removeprefix("issue_")):
                # DEFER, don't drive (#302 review round 10): this brief was authored
                # while the closure-era notes.json was still in place — it never saw
                # the reopen discussion, and keeping it would carry that stale
                # context through Do/Check (and possibly publish) in this very run.
                # Set THIS brief aside, clear the marker + set the notes aside, and
                # the bundle reads UNPLANNED — the next Plan seeds the fresh thread
                # and re-briefs with the reopen context in view.
                # Brief FIRST, marker SECOND (#302 review round 15): clearing the
                # marker while the stale brief could not be moved would leave the
                # bundle reading PLANNED — straight into this run's drive set with
                # the stale context the deferral exists to keep out.
                aside = _brief_aside(bp, "brief.stale-reopen-context")
                if aside is None:
                    # The helper printed what happened; the marker was NOT touched,
                    # so the bundle stays terminal (RESOLVED) — fail closed.
                    continue
                cleared = sources.clear_resolved_marker(b)  # closure-era notes aside
                brief_note = ("the brief aside (" + aside.name + ")"
                              if aside is not bp else "the brief removed")
                if cleared:
                    print(f"plan: {name} — the tracker issue is OPEN again, but this "
                          f"session's brief was authored from the closure-era notes; "
                          f"cleared the stale resolved marker, set the notes aside / "
                          f"{brief_note}, and DEFERRED the bundle — the next Plan "
                          "re-briefs it from the fresh thread", file=sys.stderr)
                else:
                    # #302 review round 11: never claim "cleared" over a failed
                    # rename — the bundle honestly remains RESOLVED (the stale brief
                    # is still set aside: it must not drive in any case).
                    print(f"plan: {name} — the tracker issue is OPEN again, but the "
                          f"closure-era notes could not be set aside; {brief_note} "
                          "and the bundle remains RESOLVED — fix the bundle "
                          "directory, then re-run", file=sys.stderr)
                continue
            aside = _brief_aside(bp, "brief.superseded-by-resolution")
            if aside is None or aside is bp:
                continue  # the helper printed what happened (or the DELETED line)
            print(f"plan: {name} — the session briefed a RESOLVED tracker item; the brief "
                  f"was set aside as {aside.name} (the issue was settled in the tracker; "
                  "reopen it there to plan it again)", file=sys.stderr)


def _brief_aside(bp: Path, stem: str) -> Path | None:
    """Move ``bp`` out of the active brief slot, FAIL CLOSED (#302 review round 14).

    A unique destination per rejection (#302 review round 3) keeps every set-aside
    artifact inspectable. When the rename fails (locked file on Windows, an I/O
    error) the brief is DELETED instead — losing the planner's inspectable copy
    beats the alternative, where an authored brief survives the failed rejection,
    shadows the still-present resolved marker as PLANNED on the next run, and drives
    stale/settled work through Do/Check.

    Returns the set-aside path on a successful rename; ``bp`` ITSELF when the
    fallback deletion emptied the slot (#302 review round 16 — the slot IS empty, so
    a reopen deferral may still proceed to clear the marker; renaming being
    unavailable must not keep suppressing the reopened issue run after run); and
    ``None`` only when the slot could NOT be emptied, after a loud
    manual-intervention line. The helper prints what happened on every non-rename
    path; contained per-bundle — a failure must not abort the batch Plan session's
    remaining bundles."""
    aside = bp.with_name(f"{stem}.md")
    n = 2
    while aside.exists():
        aside = bp.with_name(f"{stem}-{n}.md")
        n += 1
    try:
        bp.rename(aside)
        return aside
    except OSError:
        try:
            bp.unlink()
            print(f"plan: {bp.parent.name} — could not set the brief aside (rename "
                  f"failed); it was DELETED instead so it cannot drive settled/stale "
                  "work", file=sys.stderr)
            return bp  # slot emptied — the caller's deferral/rejection proceeds
        except OSError as exc:
            print(f"plan: {bp.parent.name} — could not set aside OR remove the "
                  f"active brief ({exc}); MANUAL INTERVENTION required: the bundle "
                  f"will read PLANNED over a resolved tracker item until {bp} is "
                  "moved out of the way", file=sys.stderr)
            return None


def _warn_unseeded_briefs(cfg: Config, before: set[str]) -> None:
    """After a CSV/default batch Plan, flag issues briefed THIS session whose Plan sources were
    never seeded (#190).

    On the id-seeded path each bundle's notes/sources are fetched first; on the CSV/default
    path the planner picks the ids *mid-session*, so that per-bundle seed never runs — those
    briefs rest on the CSV row alone, missing the reporter thread / attached repro. ``before``
    is the set of bundles that already carried a ``brief.md`` before this session (NOT just the
    existing dir names — an ``issue_<id>`` dir can pre-exist UNPLANNED and gain its brief now),
    so a bundle is freshly briefed iff it has a brief that ``before`` lacked. We never auto-run
    the seeders unattended (a tracker scraper is human-in-the-loop — a browser, a login), so
    surface it as a VISIBLE sub-step: name the ids and tell the human to seed + refine before
    the work is driven. No-op when no Plan source is configured (the CSV/docs are then the only
    source) or every fresh brief already carries notes.json / a sources/ dir."""
    if not (cfg.notes_cmd or cfg.plan_sources):
        return
    unseeded = sorted(
        d.name.removeprefix("issue_")
        for d in cfg.bundle_root.glob("issue_*")
        if d.name not in before and (d / "brief.md").exists()
        and not (d / "notes.json").exists() and not (d / "sources").is_dir())
    if not unseeded:
        return
    print(
        f"\nplan: {len(unseeded)} issue(s) briefed this session WITHOUT seeded tracker notes "
        f"({', '.join(unseeded)}) — the planner chose them mid-session, so they rest on the CSV "
        f"row alone (no reporter discussion, attached repro, or 'fixed in' hints). Seed their "
        f"notes/sources (your configured Plan source is human-in-the-loop — a browser / login) "
        f"and refine the briefs before driving them; don't let the thin briefs flow on "
        f"unreviewed (#190).",
        file=sys.stderr)


def _plan_batch_prompt(cfg: Config, csv: str | None, ids: list[str] | None = None) -> str:
    fix_tpl = cfg.templates_dir / "brief.md.tpl"
    geps_tpl = cfg.templates_dir / "design-proposal.md.tpl"
    tpl_line = (
        f"use the fitting template: a bug fix → {fix_tpl}; a feature / enhancement → "
        f"{geps_tpl}. Keep the parsed `- **Label:** value` field shape; set `Difficulty` "
        "(the change's blast-radius / cross-file reach, NOT edge-case density) for routing")
    if ids:
        listing = ", ".join(ids)
        return (
            "You are the Plan leaf of a PDCA cycle, in BATCH mode over a SPECIFIC id list: "
            f"{listing}. Brief EACH listed id. For each, read its bundle's "
            f"`{cfg.bundle_root}/issue_<id>/notes.json` (the seeded triage notes / comment "
            "thread) as the source of truth"
            + (f", and consult the row for it in the tracker export at '{csv}' too" if csv else "")
            + ". The notes/tracker are the source: do NOT scan THIS harness repo for issue "
            "info, and cite the target source via `git -C <checkout> ...` (never "
            f"`cd <checkout> && ...`). Write `{cfg.bundle_root}/issue_<id>/brief.md` for each "
            f"— {tpl_line}. If a listed id genuinely should NOT be briefed (no actionable "
            "defect), leave it UNPLANNED (write no brief.md) and say why. One id = one "
            "`issue_<id>/brief.md`. Plan only — do not implement. After each brief is "
            "written, verify it with `/handoff issue_<id>` (ids required, one bundle per "
            "invocation). That is your self-check; when the session ends, the driver "
            "re-checks every listed bundle and reports anything unmet to the human."
        )
    tracker_csv = csv or cfg.tracker_export_csv
    src = f"the tracker export at '{tracker_csv}'" if tracker_csv \
        else "the input documents the human shares"
    return (
        "You are the Plan leaf of a PDCA cycle, in BATCH mode. With the human, read "
        f"{src} on the {cfg.tracker_system or 'tracker'} and decide which issues to brief "
        "— there may be SEVERAL. The tracker rows are the source of truth: do NOT scan "
        "THIS harness repo for issue info, and cite the target source via "
        "`git -C <checkout> ...` (never `cd <checkout> && ...`). For EACH chosen issue "
        f"create a bundle directory `{cfg.bundle_root}/issue_<id>/` containing a brief.md "
        f"— {tpl_line}; `<id>` is the "
        "tracker id. One issue = one `issue_<id>/brief.md`. Plan only — do not implement. "
        "After EACH brief is written, verify it with `/handoff issue_<id>` (ids required "
        "— the driver cannot know mid-session choices, so the passing /handoff runs are "
        "how the session names its work; if none passed, the driver tells the human "
        "when the session ends)."
    )


def _stub_plan_batch(cfg: Config, ids: list[str] | None = None) -> None:
    # Id-seeded: brief exactly the listed ids; else two default bundles (offline slice).
    for iid in (ids if ids else ("BATCH1", "BATCH2")):
        d = cfg.bundle(iid)
        d.mkdir(parents=True, exist_ok=True)
        _stub_plan(d, cfg)


# ----------------------------------------------------------------------------
# Leaf 1 — Do (builder, headless): writes patch.diff + the test + build-notes.md.
# ----------------------------------------------------------------------------
def attempt_no(d: Path) -> int:
    """This bundle's current Do attempt number (1-based). Mirrors the driver's iteration
    numbering: each iterate archives the prior attempt into ``iteration-v<N>/``, so the
    count of archives + 1 is the attempt about to run."""
    return len(list(d.glob("iteration-v*"))) + 1


def _leaf_from_spec(spec: dict, default: LeafConfig) -> LeafConfig:
    """A LeafConfig from an escalation/variant spec, inheriting any field the spec omits
    from ``default`` (so a variant need only override what differs, e.g. just ``argv``)."""
    return LeafConfig(
        mode=spec.get("mode") or default.mode,
        family=spec.get("family", default.family),
        argv=list(spec.get("argv") or default.argv),
        interactive=bool(spec.get("interactive", default.interactive)),
        agent=spec.get("agent", default.agent),
        # NB: a variant spec's `model` key is the #167 SELECTOR name (matched by the
        # brief's `Do model:`), not a CLI model id — so the profile-mapped CLI model
        # is inherited from the default leaf only; a variant sets its model via argv.
        model=default.model,
        effort=spec.get("effort", default.effort),
        # Memory bound (#420): the spec's own `memory_max` wins, else INHERIT the base
        # leaf's — a variant/escalation of the builder is the same appetite as the
        # builder, so it must not silently lose its base leaf's cap OR its "off"
        # opt-out. An unparseable spec value is "" (noted on stderr) and therefore
        # inherits too, never a guessed number.
        memory_max=(memory_max_value(spec.get("memory_max", ""),
                                     "a [[leaves.*]] variant/escalation memory_max")
                    or default.memory_max),
    )


def _when_matches(when: dict | None, d: Path, *, default: bool) -> bool:
    """The single ``when = {field, substring}`` gate predicate (issue #152): the substring is
    matched case-insensitively against the named brief field. An empty/absent condition
    yields ``default`` — the one thing the callers differ on: an advisory leaf with no
    ``when`` runs (``default=True``), a builder variant with no ``when`` is opt-in
    (``default=False``). Shared by :func:`_advisory_applies` (#64) and :func:`_variant_applies`
    (#134), so the field/substring matching lives in exactly one place."""
    when = when or {}
    needle = _when_needle(when)
    if not needle:
        return default
    return needle in brief.field(d / "brief.md", when.get("field", "")).lower()


def _when_needle(when: dict | None) -> str:
    """The substring a ``when = {field, substring}`` condition looks for, case-folded; ``""``
    for an empty or absent one, which :func:`_when_matches` answers with its ``default``."""
    return ((when or {}).get("substring") or "").lower()


def _variant_applies(spec: dict, d: Path) -> bool:
    """True iff this builder variant's ``when`` matches bundle ``d``'s brief (issue #134).
    **Default-open**: a variant with no condition (or an absent/non-matching field) does NOT
    apply, so a missing difficulty tag falls back to the default builder rather than silently
    reducing capability. Delegates to the shared :func:`_when_matches`."""
    return _when_matches(spec.get("when"), d, default=False)


def _routed_variant(d: Path, cfg: Config) -> dict | None:
    """The first ``[[leaves.builder_variant]]`` whose ``when`` matches the brief (issue
    #134), or ``None``."""
    return next((spec for spec in cfg.builder_variants if _variant_applies(spec, d)), None)


def _explicit_model_variant(d: Path, cfg: Config) -> dict | None:
    """The builder variant the brief names by ``- **Do model:** <name>`` (issue #167), or
    ``None``. An explicit per-bundle choice matches a variant's ``model`` key (case-folded)
    and **overrides** the ``when`` routing — so a bundle can pin its Do backend directly,
    no ``when`` gate required. A name matching no variant is a no-op (warned), falling back
    to the ``when`` routing / default builder."""
    if not cfg.builder_variants:  # nothing to match; skip the brief read (no variants ⇒ no-op)
        return None
    wanted = brief.do_model(d / "brief.md")
    if not wanted:
        return None
    for spec in cfg.builder_variants:
        if str(spec.get("model", "")).strip().lower() == wanted.lower():
            return spec
    print(f"leaves: brief 'Do model: {wanted}' matches no [[leaves.builder_variant]] "
          "`model` — using the routed/default builder", file=sys.stderr)
    return None


SIZING_FILE = "sizing.json"
#: The prefix of the file :func:`_stamp` writes a verdict to before renaming it into place
#: (#918): unowned, so a leftover is no state.
_STAMP_PREFIX = ".pdca-stamp-"


def _pointer_clause(d: Path, cfg: Config) -> str:
    """What to tell the sizer about a pointer brief's planning artifact."""
    artifact = brief.planning_artifact(d / "brief.md")
    if not artifact:
        return ""
    resolved = _artifact_path(d, cfg, artifact)
    if resolved is None:
        # Say so rather than naming a path the leaf cannot open: a URL, or an artifact
        # outside the tree. Sizing the pointer alone is then the honest answer, and the
        # verdict is not cached because neither the model nor the digest saw the plan.
        return (f" — the brief points at `{artifact}`, which is not readable from here, so "
                "size what the brief itself states and say in `confidence` that the "
                "authoritative plan was unavailable")
    return (f" AND the planning artifact it points at ({resolved}) — for a pointer brief "
            "THAT document is the plan, and sizing the pointer alone would score a "
            "three-migration project as one small slice")


def _sizer_prompt(d: Path, cfg: Config) -> str:
    return (
        "You are the SIZER. Read " + str(d / "brief.md")
        + _pointer_clause(d, cfg)
        + ". Answer ONE question: "
        "how many INDEPENDENTLY SHIPPABLE outcomes does this brief describe? An outcome is "
        "independently shippable if it could be its own PR — its own defect, its own success "
        "criterion, its own test — without waiting on the others.\n\n"
        "This is the judgment structural features cannot make. Do NOT re-estimate size from "
        "word counts or file counts; the driver already has those. Size is not the question; "
        "DECOMPOSABILITY is.\n\n"
        "Write exactly one file, " + str(d / SIZING_FILE) + ", and nothing else:\n"
        '{"band": "ok|watch|oversized", "independent_outcomes": ["…"], '
        '"proposed_seams": ["…"], "confidence": "low|medium|high"}\n\n'
        "band: `ok` = one outcome. `watch` = arguably two, or one with a large uncertain "
        "surface. `oversized` = two or more that could each ship alone.\n"
        "Propose seams; do NOT cut them — the split is authored in PLAN, by the human, "
        "before Do dispatches."
    )


def _read_sizing(d: Path) -> dict | None:
    """The sizer's verdict, or None if absent/unreadable/not an object.

    Tolerant like every other bundle-file read: a malformed verdict must leave the
    structural estimate exactly as it was, never crash the beat that consulted it.
    """
    p = d / SIZING_FILE
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _sizer_escalates(verdict: dict | None, spec: dict) -> bool:
    """Whether ``spec`` fires against the first-pass verdict.

    Matches on the leaf's own output — band and/or confidence — because that is the only
    place the signal exists. An absent verdict never escalates: a leaf that failed to
    answer is not evidence that a stronger one would.
    """
    if not verdict:
        return False
    bands = [str(b).lower() for b in spec.get("on_band", [])]
    confs = [str(c).lower() for c in spec.get("on_confidence", [])]
    band = str(verdict.get("band", "")).lower()
    conf = str(verdict.get("confidence", "")).lower()
    # OR across the declared conditions, and a spec declaring NEITHER never fires — an
    # empty spec must not escalate every bundle, which is the failure a truthiness test
    # would produce.
    return (bool(bands) and band in bands) or (bool(confs) and conf in confs)


def run_sizer(d: Path, cfg: Config) -> dict | None:
    """Run the cheap-model size judgment over a brief, returning its verdict (#320).

    Optional by construction: with no ``[leaves.sizer]`` in ``pdca.toml`` the leaf is a
    stub and this writes nothing a model produced, so an instance taking a `copier update`
    gains no model call it never asked for.

    Escalation is over the leaf's OWN first pass — a `watch` or low-confidence answer is
    exactly when a stronger model earns its cost, and no brief field predicts that. At most
    one escalation runs: this is a corroborating signal, not a search.
    """
    bp = d / "brief.md"
    if not bp.exists():
        return None
    if cfg.sizer.mode != "command":
        return _stub_sizer(d)

    # One paid verdict per BRIEF, not per beat. The policy is evaluated before Do and
    # again before Check (#321), so a naive re-invoke doubles the cost of every cycle —
    # four calls with an escalation — and lets the second nondeterministic answer overwrite
    # the first. The verdict is a function of the brief, so it is stamped with the brief's
    # digest and reused while that digest holds; an iterate that rewrites the brief changes
    # it and earns a fresh pass. This also subsumes the stale-artifact problem the
    # unconditional unlink was guarding: a verdict from a DIFFERENT brief never matches.
    # Read only from a file the driver could have stamped, in a bundle it can write (#918):
    # the verdict of a pass that left a finding is taken out, from a bundle that pass sealed
    # too. Only a host that denies the driver even that leaves one, emptied where it can be,
    # and one it could not even empty or look up is not reused while it stays as it is.
    # This beat goes to a fresh pass instead, refused while that file cannot be removed.
    digest = _sizer_key(d, cfg, bp)
    existing = _read_sizing(d) if _verdict_reusable(d / SIZING_FILE) else None
    if digest and existing is not None and existing.get("brief_sha") == digest:
        return existing

    verdict = _sizer_pass(cfg.sizer, d, cfg, "sizer")
    for spec in cfg.sizer_escalation:
        if _sizer_escalates(verdict, spec):
            escalated = _sizer_pass(_leaf_from_spec(spec, cfg.sizer), d, cfg,
                                    "sizer (escalated)")
            if escalated is not None:
                return _stamp(d, escalated, digest)
            # An escalation that produced nothing must not discard the first pass: the
            # cheap verdict is still the best evidence available. Restore it to DISK too —
            # the escalation pass unlinks the artifact before running, so returning it only
            # in memory would leave the bundle without the sizing record it did earn.
            return _stamp(d, verdict, digest)
    return _stamp(d, verdict, digest)


def current_sizing(d: Path, cfg: Config) -> dict | None:
    """The stored verdict IF it was given for the brief as it stands now — else None.

    `_read_sizing` is the raw read and does not check the stamp. Every FREE reader — the
    BUILT-time advisory, `pdca size` — must use this instead: `sizing.json` is not archived
    by an iterate, so a bundle re-planned from `oversized` to a small single-outcome brief
    still carries the old verdict on disk. Showing those seams, or folding that band into
    a fresh estimate, states the opposite of the truth about the current brief.

    A verdict whose inputs cannot be fingerprinted (an unfetchable planning artifact) was
    never stamped, so it is not reusable either — the same safe direction `_sizer_key` takes.
    """
    verdict = _read_sizing(d)
    bp = d / "brief.md"
    if verdict is None or not bp.exists():
        return None
    key = _sizer_key(d, cfg, bp)
    return verdict if key and verdict.get("brief_sha") == key else None


def _sizer_key(d: Path, cfg: Config, bp: Path) -> str:
    """The cache key for a sizing verdict, or "" when the inputs cannot be fingerprinted.

    A POINTER brief is the reason this is not just the brief's digest: for those, the
    planning artifact IS the plan and the sizer is told to read it, so hashing `brief.md`
    alone would reuse an `ok` verdict after the artifact grew from one outcome to three —
    suppressing exactly the advisory the pointer case exists to produce.

    An artifact that cannot be read — a URL, or a path outside the tree — yields "" and the
    verdict is NOT cached. Paying for a re-run is the safe direction when the alternative
    is silently trusting a verdict whose input may have changed underneath it.
    """
    h = hashlib.sha256(bp.read_bytes())
    # The CONFIGURATION is an input too. Adding a `[[leaves.sizer_escalation]]` that fires
    # on low confidence, or pointing the leaf at a stronger model, must earn a fresh
    # verdict — otherwise the cached answer from the weaker pass is returned and the
    # escalation the operator just configured never runs.
    h.update(repr([
        (cfg.sizer.mode, cfg.sizer.family, tuple(cfg.sizer.argv), cfg.sizer.agent,
         cfg.sizer.model, cfg.sizer.effort),
        # ORDERED per-spec, not a flattened sorted set: `run_sizer` returns on the FIRST
        # matching escalation, so reordering two rules changes which stronger model runs.
        # Flattening gave both orders the same key, and the cached verdict from the rule
        # that used to win was returned instead of running the one now promoted.
        tuple(tuple(sorted((k, repr(v)) for k, v in spec.items()))
              for spec in cfg.sizer_escalation),
    ]).encode("utf-8"))
    artifact = brief.planning_artifact(bp)
    if not artifact:
        return h.hexdigest()[:16]
    resolved = _artifact_path(d, cfg, artifact)
    if resolved is None:
        return ""
    try:
        h.update(resolved.read_bytes())
    except OSError:
        return ""
    return h.hexdigest()[:16]


def _artifact_path(d: Path, cfg: Config, artifact: str) -> Path | None:
    """The planning artifact as a path the LEAF can open, or None.

    Resolved against the bundle first and then the target checkout, and returned ABSOLUTE
    — the sizer runs with the bundle as its cwd, so handing it the brief's target-relative
    string (`docs/adr/0042.md`) names a file it cannot find. The prompt and the cache key
    both go through here, or the key hashes a document the model never read.

    A URL, or a path that resolves nowhere, yields None: the leaf then sizes the brief
    alone and the verdict is not cached, since neither the model nor the digest can see
    what the pointer points at.

    **CONTAINED to the bundle or the target checkout.** Absolute paths, `..` traversal and
    symlink escapes are refused. `Path(root) / "/etc/passwd"` returns `/etc/passwd` — an
    absolute join silently discards the root — so without this a brief declaring
    `Planning artifact: /etc/passwd` would have the prompt instruct a command-mode sizer,
    with `Read` pre-authorised, to open it.

    The rubric loader already refuses the same shapes, and the argument is stronger here:
    a rubric path comes from `pdca.toml`, which a human wrote, while a planning artifact
    comes from `brief.md`, which a MODEL wrote.
    """
    if not artifact or Path(artifact).is_absolute():
        return None
    for root in (d, rubric_mod._target_root(d, cfg)):
        if root is None:
            continue
        try:
            base = Path(root).resolve()
            candidate = (base / artifact).resolve()
            candidate.relative_to(base)          # refuses `..` and symlink escapes
            if candidate.is_file():
                return candidate
        except (OSError, ValueError):
            continue
    return None


def _stamp(d: Path, verdict: dict | None, digest: str) -> dict | None:
    """Record which brief a verdict was given for, and (re)write it to the bundle.

    Also restores the artifact after a failed escalation: `_sizer_pass` unlinks before each
    run, so a fallback that returned the cheap verdict only in memory left the bundle with
    no sizing record at all.

    Written under a fresh unowned name beside it, then renamed over it (#918): never
    through what is at ``sizing.json`` now, where a link a leaf left would lead into
    another file — a Plan file, or one outside the bundle.
    """
    if verdict is None:
        return None
    stamped = {**verdict, "brief_sha": digest} if digest else dict(verdict)
    tmp = d / f"{_STAMP_PREFIX}{os.urandom(6).hex()}"
    made = False
    try:
        with open(tmp, "x", encoding="utf-8") as fh:
            made = True
            fh.write(json.dumps(stamped, indent=2) + "\n")
        os.replace(tmp, d / SIZING_FILE)
    except OSError:  # the stamp is a cache key, never a hard requirement
        if made:
            with contextlib.suppress(OSError):
                tmp.unlink()
    return stamped


def _sizer_pass(leaf: LeafConfig, d: Path, cfg: Config, label: str) -> dict | None:
    """One sizer invocation. Never reuses a previous verdict, and never raises for its own
    failure.

    ADVISORY means advisory: a non-zero exit, a rate limit or a missing executable must
    leave the structural estimate usable rather than abort the beat that consulted it —
    an optional corroborating signal has no business taking the cycle down with it.

    The artifact is unlinked FIRST so a pass that exits cleanly without writing cannot be
    read as having produced the previous run's answer — most likely when an existing
    bundle is switched from stub to command mode, where a stale `ok` would silently stand
    in for a verdict the model never gave.

    The pass runs IN the bundle, in the Do beat before the builder, so what it writes there
    is under the builder's provenance rule (#918): listed and held just before it launches
    (:func:`_sizer_hold`), audited once it stops, however it stopped (:func:`_after_sizer`).
    A pass that left more in the bundle than a verdict of its own at ``sizing.json`` raises
    :class:`DoRefused`, whether it exited 0 or failed: the advisory contract covers the
    sizer's own failure, not that. So does a previous verdict that cannot be removed before
    launch, or a bundle that cannot be listed, written to or read then: neither the sizer
    nor the builder is started.
    """
    try:
        (d / SIZING_FILE).unlink(missing_ok=True)
    except OSError as exc:  # left in place, it could be read as this pass's own verdict
        raise _refuse(d, f"the previous verdict {json.dumps(SIZING_FILE)} could not be removed "
                         f"before the {label} runs ({json.dumps(str(exc))}), so a verdict it did "
                         f"not give could be read as its own; neither the {label} nor the "
                         f"builder was started. Remove it from {json.dumps(str(d))} by hand, "
                         "then re-run.") from exc
    launch = _sizer_hold(d, label)
    try:
        _invoke(leaf, d, _sizer_prompt(d, cfg), cfg=cfg, label=label)
    except Exception as exc:  # noqa: BLE001 — an advisory leaf never aborts the beat…
        _after_sizer(d, label, launch, failed=exc)  # …unless it left a finding
        print(f"leaves: {label} did not run ({exc}) — continuing on the structural "
              "estimate alone", file=sys.stderr)
        return None
    except BaseException:
        with contextlib.suppress(Exception):  # an interrupt: cleaned up and named, goes on
            _after_sizer(d, label, launch, stopped=True)
        raise
    _after_sizer(d, label, launch)
    return _read_sizing(d)


# ----------------------------------------------------------------------------
# The sizer under the provenance rule (#918, of #908). A bundle file counts as evidence only
# if the beat that owns it wrote it (`state.EVIDENCE_OWNERS`). The sizer — first pass and
# escalation — runs in the bundle during the Do beat, before the builder, and the driver
# records only its verdict (`sizing.json` by that exact name, a regular file of its own)
# for it. So each pass gets the builder's listing and hold just before it launches and is
# judged by the builder's rule once it stops, bar that no file stays in place for Check:
# what it planted is taken out (`_scrub_planted`), what it changed or removed among the
# entries there at launch is put back from bytes held in driver memory (`_take_hold` /
# `_Hold.settle`), all of it is named on ONE line, its verdict is discarded, and the
# builder does not start in that beat (`_refuse` → `DoRefused`). A bundle it left
# unwritable or unlistable, an entry it left that can no longer be looked up, and a link at
# `sizing.json` count the same. Only the driver's own user could have shut the bundle, so
# the driver opens it to itself for that whole clean-up and sets its mode back as the pass
# left it (`_opened_to_owner`): a forged set shut in it is taken out all the same, never
# left to read past PLANNED. As for the builder, an unowned name is no state and is left
# alone, Do's own paths are compared but never held, and a rubric snapshot is never put
# back: the next Do makes it again. Unlike the builder's hold, Do's own paths must be
# readable at launch too: one that reads "?" then and after the pass would compare equal
# however the pass changed it.
# ----------------------------------------------------------------------------
class _SizerLaunch(NamedTuple):
    """What :func:`_sizer_hold` took just before a sizer pass launched (#918)."""
    before: dict[str, tuple]  # each audited entry, there or not, with its `_fingerprint`
    owned: list[str]          # Do's paths (`_do_owned_names`), read before launch
    hold: _Hold               # the launch bytes of what can be put back


def _sizer_audited(name: str) -> bool:
    """True for a top-level bundle entry some beat owns, bar the sizer's own verdict — the
    one entry the driver records for it (#918), by that exact name: where the filesystem
    tells case apart, ``SIZING.JSON`` is another entry, which the driver never reads as the
    verdict yet owns (:func:`state.evidence_owners` folds case), so it is audited like any
    other; where it does not, a verdict written under another case is taken out, as the
    prompt names the exact path. The wrapper's logs are included, as no retry wrapper runs
    around a sizer."""
    return name != SIZING_FILE and bool(state.evidence_owners(name))


def _bundle_writable(d: Path) -> bool:
    """Whether the driver may add, rename and remove entries in bundle ``d`` itself."""
    return os.access(d, os.W_OK | os.X_OK)


def _sizer_hold(d: Path, label: str) -> _SizerLaunch:
    """The listing and hold taken just before a sizer pass launches (#918), as the builder's
    are (:func:`_bundle_listing`, :func:`_take_hold`). ``before`` is each owned top-level
    entry of bundle ``d`` bar ``sizing.json``, Do's included, and each Do-owned path of
    ``owned`` (:func:`_do_owned_names`), there or not, with its :func:`_fingerprint`;
    ``hold``, the launch bytes of each entry that can be held, Do's paths left out as the
    builder's hold leaves them (so nothing below a top-level entry is ever put back by its
    path). Raises :class:`DoRefused` — neither this pass nor the builder started — when the
    bundle cannot be listed or written to, or an entry in it read, Do's own paths included:
    a change the sizer made there could not be seen, as an entry that reads "?" before the
    pass and after it compares equal (:func:`_fingerprint`)."""
    try:
        owned = _do_owned_names(d)
        before = {n: _fingerprint(d / n) for n in os.listdir(d) if _sizer_audited(n)}
    except OSError as exc:
        raise _refuse(d, f"cannot list the bundle ({json.dumps(str(exc))}) before the {label} "
                         f"runs in it; neither the {label} nor the builder was started.") from exc
    if not _bundle_writable(d):
        raise _refuse(d, f"cannot write to the bundle {json.dumps(str(d))}, so nothing the "
                         f"{label} changed in it could be taken out or put back; neither the "
                         f"{label} nor the builder was started. Make it writable, then re-run.")
    before |= {n: _fingerprint(d / n) for n in owned if _mine(n) and n not in before}
    # Every entry, Do's own paths too: unlike the builder's hold, `[]` leaves none to Do.
    _refuse_unreadable(d, _unreadable(before, []), label)
    return _SizerLaunch(before, owned, _take_hold(d, before, owned, who=label))


def _absent(fp: tuple) -> bool:
    """True for the :func:`_fingerprint` of an entry that was not there."""
    return fp == (("", "gone"),)


def _there(p: Path) -> bool | None:
    """Whether bundle path ``p`` is there, a link at it counted as itself (#918): ``False``
    when it is not — nor can be, under something that is no directory — and ``None`` when
    that cannot be seen, a lookup the host denied. ``os.path.lexists`` answers ``False`` to
    both, and an entry the driver cannot see is no entry shown gone. Never raises an
    ``Exception``."""
    try:
        os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except Exception:  # noqa: BLE001 — EACCES and the like: whether it is there is unknown
        return None
    return True


def _named_owned() -> list[str]:
    """Each top-level name the owner table spells out in full, with no pattern, bar the
    sizer's verdict: what can still be looked for by name in a bundle that cannot be listed
    (#918)."""
    return [n for n in state.EVIDENCE_OWNERS
            if not any(c in n for c in "*?[") and n != SIZING_FILE]


class _SizerAudit(NamedTuple):
    """What :func:`_sizer_audit` found a sizer pass left in its bundle (#918)."""
    planted: list[str]  # owned entries that appeared, and Do's own that changed: taken out
    changed: list[str]  # other entries there at launch that changed or went: put back
    went: list[str]     # Do's own paths there at launch that went: named, never put back
    unseen: list[str]   # entries whose lookup is now denied: neither shown nor undone
    unlisted: Exception | None  # why the bundle could not be listed, when it could not


def _sizer_audit(d: Path, before: dict[str, tuple], owned: list[str]) -> _SizerAudit:
    """What a sizer pass left in bundle ``d`` against its launch listing ``before`` (#918),
    by the builder's rule (:func:`_audit_bundle`) with no file left in place for Check.
    *planted*, to take out: an owned entry that appeared, whoever owns it; a Do-owned path
    of ``owned`` there at launch that changed, as what a builder writes straight into the
    bundle is taken out (:func:`_bring_in`); and a changed rubric snapshot, which the next
    Do makes again. *went*: a Do-owned path there at launch that is gone — as for the
    builder, Do's own paths are never put back. *changed*: any other entry there at launch
    that differs or went — put back when held (:meth:`_Hold.settle`), named as not put back
    when not. *unseen*: an entry that now differs and whose lookup the host denies
    (:func:`_there`), so it is neither shown gone nor taken out or put back. Each entry of
    ``before``, Do's paths among them, is read by its name, as :func:`_audit_known` reads
    them, and so — when the bundle cannot be listed (*unlisted*) — is each name the owner
    table spells out (:func:`_named_owned`), the close marker among them: a plant under one
    is still found and taken out. Only one under a pattern (``iteration-v*``, …) cannot be
    found. ``before`` holds no entry that read "?" (:func:`_sizer_hold`), so an entry that
    cannot be read now differs from it. Never raises an ``Exception``."""
    unlisted: Exception | None = None
    try:
        planted = [n for n in os.listdir(d) if _sizer_audited(n) and n not in before]
    except Exception as exc:  # noqa: BLE001 — whatever stops the listing, read by name
        unlisted = exc
        # A name that matches an entry there at launch in all but case IS that entry where
        # the filesystem ignores case: it is compared below, never taken out as a plant.
        launched = {n.casefold() for n in before}
        planted = [n for n in _named_owned()
                   if n.casefold() not in launched and os.path.lexists(d / n)]
    changed: list[str] = []
    went: list[str] = []
    unseen: list[str] = []
    for n, fp in before.items():
        if _fingerprint(d / n) == fp:
            continue
        there = _there(d / n)
        if there is None:
            unseen.append(n)
        elif _absent(fp):
            if there:  # not there at launch: whatever is there now was planted
                planted.append(n)
            # Else it still is not there: what differs is something that is no directory
            # above it, under an unowned name, which is no state.
        elif there and (_left_to_do(n, owned) or _is_snapshot(n)):
            planted.append(n)
        elif _left_to_do(n, owned):
            went.append(n)
        else:
            changed.append(n)
    return _SizerAudit(sorted(set(planted)), changed, went, unseen, unlisted)


def _own_file(p: Path) -> bool:
    """True if ``p`` is a regular file of its own: no link, and no name another entry
    shares (one hard link)."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _verdict_reusable(p: Path) -> bool:
    """True if the sizer verdict at ``p`` may be reused (#918): a regular file of its own
    that the driver can write, in a bundle it can write, as :func:`_stamp` leaves it. The
    verdict of a pass that left a finding is taken out (:func:`_discard_verdict`), from a
    bundle that pass sealed too; only a host that denies the driver even that leaves one
    there, emptied where that can be done. One it could not even empty is a link, a shared
    name, a file the driver may not write or one it could not even look up — in a bundle it
    then cannot write either — and fails this while it stays so."""
    return _own_file(p) and os.access(p, os.W_OK) and _bundle_writable(p.parent)


def _empty_in_place(p: Path) -> bool:
    """Empty the regular file of its own at ``p`` where it is (#918). It is opened without
    following a link (where the host can refuse to: the file opened must also be the one
    ``lstat`` found there) or blocking on a FIFO, and must share its name with no other
    entry, so nothing lands in another file. An empty file is no verdict
    (:func:`_read_sizing`). True once emptied; never raises an ``Exception``."""
    flags = (os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    try:
        was = os.lstat(p)
        if not stat.S_ISREG(was.st_mode) or was.st_nlink != 1:
            return False
        fd = os.open(p, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (was.st_dev, was.st_ino) or st.st_nlink != 1:
            return False
        os.ftruncate(fd, 0)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _mode_of(d: Path) -> int | None:
    """The permission bits of ``d`` (through a link), or ``None`` when they cannot be read."""
    try:
        return stat.S_IMODE(os.stat(d).st_mode)
    except OSError:
        return None


@contextlib.contextmanager
def _opened_to_owner(d: Path):
    """Bundle ``d`` opened to its owner for the block alone, then set back to the mode it
    had (#918); yields that mode once it was opened, else ``None``. A sizer pass that shut
    the bundle — leaving its owner no read, write or search bit, as ``chmod 555 .``,
    ``chmod 300 .`` or ``chmod 600 .`` do — could change that mode only as its owner, and it
    runs as the driver's own user, so the driver can open it again to take out and put back
    what that pass left there (:func:`_after_sizer`). Opens nothing when the owner already
    has every bit, or when the mode cannot be read or set (a bundle another user owns).
    Whether it was set back is for the caller to read back (:func:`_mode_of`). Raises no
    ``Exception`` of its own."""
    was = _mode_of(d)
    if was is None or was & stat.S_IRWXU == stat.S_IRWXU:
        was = None
    else:
        try:
            os.chmod(d, was | stat.S_IRWXU)
        except OSError:
            was = None
    try:
        yield was
    finally:
        if was is not None:
            with contextlib.suppress(OSError):
                os.chmod(d, was)


def _discard_verdict(d: Path) -> str:
    """Discard the verdict a sizer pass that left a finding wrote in bundle ``d`` (#918), so
    no later beat reuses it, and say what became of it — looked up again afterwards, never
    assumed: ``""`` once it is not there (taken out, or none was); ``"emptied"`` when it could
    not be taken out and was emptied where it is; ``"kept"`` when neither worked; and
    ``"unseen"`` when whether it is there cannot be seen (:func:`_there`, a lookup the host
    denied), so it was neither shown gone nor taken out. Run in a bundle the caller has
    opened to its owner when the pass shut it (:func:`_after_sizer`): left there, the
    verdict would be reused, and the sizer and its audit skipped, as soon as anyone opened
    the bundle. Only a host where the driver cannot open the bundle or take the verdict out
    even so — a bundle another user owns, a policy no file mode shows — leaves any of the
    last three, and neither of the last two is reused (:func:`_verdict_reusable`) while it
    stays as it is. Never raises an ``Exception``."""
    p = d / SIZING_FILE
    if _there(p) is not False:
        _scrub_planted(d, [SIZING_FILE])
    there = _there(p)
    if there is False:
        return ""
    if there and _empty_in_place(p):
        return "emptied"
    return "kept" if there else "unseen"


def _after_sizer(d: Path, label: str, launch: _SizerLaunch, *,
                 failed: Exception | None = None, stopped: bool = False) -> None:
    """After a sizer pass (#918): take out what it planted, put back what it changed, and —
    when it left anything — discard its verdict too (:func:`_discard_verdict`) and refuse
    the builder with ONE line naming all of it (:func:`_refuse`). Each of these counts: an
    owned entry planted, changed or removed — Do's own included, though as for the builder
    those are never put back; an entry, or ``sizing.json``, that can no longer be looked up;
    a bundle that can no longer be listed or written to; and a ``sizing.json`` that is no
    regular file of its own the driver can read — through a link the driver would read the
    verdict from, and stamp it into, whatever it leads to, and an unreadable one would stop
    the builder's own pre-launch check under the builder's name. A finding wins over the
    sizer's "advisory" contract, which covers its own failure only (``failed``;
    ``stopped``: an interrupt). Returns when the pass left nothing.

    A bundle the pass left unlistable or unwritable is named so, as read before anything
    opens it, then opened to its owner for the whole clean-up — the audit, what is taken out
    and put back, and the verdict's discard — and set back to the mode the pass left
    (:func:`_opened_to_owner`): a forged set it shut in is taken out like any other. Where
    it could not be opened, that bundle, and what could not be taken out, put back or looked
    up, are named with the state the bundle reads, not to be trusted; so is a verdict that
    could not be shown gone. An interrupt that landed inside a put-back goes on once the
    line is out (:meth:`_Hold.raise_stopped`)."""
    before, hold = launch.before, launch.hold
    # Read before anything opens it, so it is still named: the driver could list the bundle
    # and write to it at launch (`_sizer_hold`).
    sealed = not _bundle_writable(d)
    unlisted: Exception | None = None
    try:
        os.listdir(d)
    except Exception as err:  # noqa: BLE001 — whatever stops the listing is named
        unlisted = err
    shut = sealed or unlisted is not None
    with _opened_to_owner(d) if shut else contextlib.nullcontext() as was:
        audit = _sizer_audit(d, before, launch.owned)
        removed, stuck = _scrub_planted(d, audit.planted)
        hold.settle(d, before, audit.changed)
        verdict_there = _there(d / SIZING_FILE)
        blind = verdict_there is None
        # A verdict is a regular file of its own that the driver can read: anything else
        # there — a link, a second name, a directory, a file it may not read — is no verdict.
        odd = bool(verdict_there) and not (_own_file(d / SIZING_FILE)
                                           and _content(d / SIZING_FILE, False)[0] == "file")
        if not (shut or audit.unlisted is not None or odd or blind or removed or stuck
                or audit.went or audit.unseen or hold.restored or hold.lost):
            hold.raise_stopped()
            return
        # A pass that left a finding gives no verdict: it is taken out — from a bundle that
        # pass shut too — and never stamped, so the next beat spawns the sizer again rather
        # than reuse it. Only a host that denies the driver even that leaves it, emptied if
        # it can be.
        discarded = _discard_verdict(d)
    opened = was is not None
    # Opened, only the audit's own listing tells whether anything could still go unseen;
    # not opened, either listing failing does, as the bundle is still as the pass left it.
    unlisted_now = audit.unlisted if opened else (audit.unlisted or unlisted)
    said = []
    if opened:
        denied = " or ".join(w for w, on in (("listed", unlisted is not None),
                                              ("written to", sealed)) if on)
        why = f" ({json.dumps(repr(unlisted))})" if unlisted is not None else ""
        back = (f"then set its mode back as the {label} left it" if _mode_of(d) == was else
                f"and its mode could NOT be shown set back as the {label} left it")
        said.append(f"the bundle itself, which the driver could list and write to when it "
                    f"started, could not be {denied} after it{why}, so the driver opened it "
                    f"to itself for the clean-up named here alone, {back}")
    elif sealed:
        said.append("the bundle itself, which the driver could write to when it started, can "
                    "no longer be written to")
    if unlisted_now is not None:
        said.append(f"the bundle could not be listed after it "
                    f"({json.dumps(repr(unlisted_now))}), so it cannot be shown to hold "
                    f"nothing else the {label} added")
    if blind:
        said.append(f"{json.dumps(SIZING_FILE)} can no longer be looked up in the bundle, so it "
                    "is no verdict")
    if odd:
        said.append(f"{json.dumps(SIZING_FILE)} is not a regular file with a name of its own "
                    "that the driver can read (a link, a second name for another file, a "
                    "directory, a file it may not read), so it is no verdict")
    if audit.unseen:
        said.append(f"{json.dumps(audit.unseen)} can no longer be looked up in the bundle, so "
                    f"whether the {label} changed it cannot be seen, and it was neither put "
                    "back nor taken out")
    if removed:
        said.append(f"{json.dumps(removed)}, written into the bundle, was taken out again")
    if stuck:
        said.append(f"{json.dumps(stuck)}, written into the bundle, could NOT be taken out")
    if audit.went:
        said.append(f"{json.dumps(audit.went)}, Do's own and there when the {label} started, "
                    "went while it ran; Do's own files are not put back, as the builder "
                    "writes them anew")
    said += _put_back_said(hold, who=label)
    try:
        now = state.state(d)
    except Exception:  # noqa: BLE001 — this line must still be printed
        now = "unreadable"
    verdict = {"": "its verdict was discarded",
               "emptied": f"its verdict {json.dumps(SIZING_FILE)} could NOT be taken out, so "
                          "it was emptied where it is",
               "kept": f"its verdict {json.dumps(SIZING_FILE)} could NOT be taken out or "
                       "emptied",
               "unseen": f"whether its verdict {json.dumps(SIZING_FILE)} is still there could "
                         "NOT be seen, so it was neither shown gone nor taken out"}[discarded]
    distrust = ""
    # The bundle the pass shut is a reason only where the driver could not open it: once it
    # did, whatever could still not be taken out, put back or seen there is one of its own.
    if (now != state.PLANNED or (shut and not opened) or stuck or audit.unseen
            or discarded in ("kept", "unseen") or unlisted_now is not None
            or any(not _is_snapshot(n) for n in hold.lost)):
        distrust = (" Do NOT trust that state or this bundle until every entry named here is "
                    "put right by hand.")
    rerun = ("re-run spawns the sizer again, and is refused again while it writes anything "
             f"but {SIZING_FILE}: fix [leaves.sizer] (and any [[leaves.sizer_escalation]]), or "
             "set [driver].size_guard = \"off\".")
    if discarded == "emptied":
        rerun = (f" Remove {json.dumps(SIZING_FILE)} by hand first: while it is there and "
                 f"cannot be removed, the sizer is not run again. Then a {rerun}")
    elif discarded in ("kept", "unseen"):  # what is there may still read as a verdict
        rerun = (f" Remove {json.dumps(SIZING_FILE)} by hand before anything else runs on this "
                 "bundle: while it cannot be removed the sizer is not run again, and once it "
                 "can be, a verdict left there could be taken for one the sizer gave. Then a "
                 f"{rerun}")
    elif shut or unlisted_now is not None:  # refused before the sizer until then
        rerun = f" Once the bundle can be listed and written to again, a {rerun}"
    else:
        rerun = f" A {rerun}"
    how = (" and was stopped" if stopped else
           f" and failed ({json.dumps(str(failed))})" if failed is not None else "")
    exc = _refuse(d, f"the {label} ran in the bundle{how} and changed more in it than its "
                     f"verdict ({SIZING_FILE}): {'; '.join(said)}. None of it is evidence: "
                     f"{verdict}, the builder was not started, and the bundle reads {now}."
                     f"{distrust}{rerun}")
    hold.raise_stopped()
    raise exc from failed


def _stub_sizer(d: Path) -> dict | None:
    """Offline placeholder: a deterministic `ok` verdict so the suite stays green with no
    model, and so `combine()` is exercised on the stub path exactly as on the real one."""
    verdict = {"band": "ok", "independent_outcomes": [], "proposed_seams": [],
               "confidence": "low", "stub": True}
    (d / SIZING_FILE).write_text(json.dumps(verdict, indent=2) + "\n", encoding="utf-8")
    return verdict


def _split_prompt(d: Path, cfg: Config) -> str:
    tpl = cfg.templates_dir / "split-proposal.md.tpl"
    # READ the sizer's stored verdict, never re-invoke it: the leaf that judged this slice
    # oversized already answered "how many independently shippable outcomes?" and proposed
    # where they divide. Sizing the brief again here would pay a second model to rediscover
    # what the first one wrote down — and the splitter is the one consumer that needs those
    # seams most.
    # `current_sizing`, not the raw read: after an iterate-plan the brief changes while
    # `sizing.json` stays, and handing the splitter seams drawn from a replaced brief tells
    # it the old decomposition describes the current one.
    verdict = current_sizing(d, cfg) or {}
    est = sizing.combine(sizing.estimate(d / "brief.md", cfg), verdict or None, cfg)
    # LIST or nothing. The verdict is model output and the contract tolerates an untidy
    # schema — but tolerant has to mean ignored, not iterated: `proposed_seams: 1` raised
    # TypeError here, and `do_split` has already unlinked the previous proposal by then.
    _out = verdict.get("independent_outcomes")
    _seam = verdict.get("proposed_seams")
    outcomes = [str(o) for o in _out] if isinstance(_out, list) else []
    seams = [str(s_) for s_ in _seam] if isinstance(_seam, list) else []
    prior = ""
    if outcomes or seams:
        prior = (
            "\n\nThe sizer has already looked at this brief. Treat its answer as a "
            "STARTING POINT, not a verdict to ratify — it saw only the brief, you may "
            "disagree, and saying so with a reason is more useful than agreeing.\n"
            + ("  outcomes it identified: " + "; ".join(outcomes) + "\n" if outcomes else "")
            + ("  seams it proposed: " + "; ".join(seams) + "\n" if seams else ""))
    return (
        f"You are the SPLITTER. Read {d / 'brief.md'}. This slice has been judged too "
        "large to build as one cycle. The driver sized it "
        f"{est.band}: {'; '.join(est.reasons) or 'no structural signal'}.{prior}\n\n"
        # A split OF a split child is the case this exists for (#458): the splitter is being
        # asked to decompose a bundle whose size may be the previous split's own metadata.
        + _split_provenance_note(d) +
        f"Fill {tpl} and write the result to {d / split.PROPOSAL} — exactly one file, "
        "nothing else. Do NOT create bundles, branches or tracker items, and do NOT edit "
        "brief.md. The split is authored in PLAN, by the human: they read your proposal "
        "and run `pdca split <id> --accept`, which files the child issues and materialises "
        "the briefs. You write prose; that command does the rest.\n\n"
        "Each child must be independently shippable — its own defect, success criterion, "
        "test and PR. Prefer fewer, larger children: each costs a full cycle, so a split "
        "into six that could have been two is its own kind of oversizing.\n\n"
        "The `Depends on:` / `Conflicts with:` fields BETWEEN children are the point. Get "
        "them right and the scheduler needs no new code — independent children run in one "
        "parallel wave, dependent ones stack. Keep the `<!-- pdca:child … -->` delimiters "
        "exactly as the template writes them: a child body is a full draft brief and may "
        "contain arbitrary headings and fenced code, so nothing that could appear inside a "
        "child can mark its edge."
    )


def do_split(d: Path, cfg: Config) -> int:
    """Run the splitter leaf over a briefed bundle (#322). Returns a process code."""
    if not (d / "brief.md").exists():
        print(f"split: {d.name} has no brief.md to split", file=sys.stderr)
        return 1
    # A frozen bundle is history. Writing a fresh proposal into a COMPLETE or DISCONTINUED
    # record — and letting --accept overwrite its close marker and build notes — would
    # rewrite an audit trail and spawn work nobody asked for.
    st = state.state(d)
    if st in (state.COMPLETE, state.DISCONTINUED, state.RESOLVED):
        print(f"split: {d.name} is {st} — refusing to split a frozen bundle",
              file=sys.stderr)
        return 1
    # Clear any previous proposal FIRST: `_invoke` ignores an interactive leaf's exit code,
    # so a cancelled rerun would otherwise leave the old file in place and report success,
    # and --accept would materialise a proposal for an earlier version of the brief.
    (d / split.PROPOSAL).unlink(missing_ok=True)
    if cfg.splitter.mode == "command":
        _invoke(cfg.splitter, d, _split_prompt(d, cfg), cfg=cfg, label="splitter")
    else:
        # Never a silent skip (#466): the operator's only OTHER signal that no model ran
        # is recognising the fixture text by eye, after `--accept` has already had a
        # chance to file it. Say so here, at the moment the stub branch is taken.
        print(f"split: [leaves.splitter] mode is {cfg.splitter.mode!r}, not \"command\" — "
              f"writing the OFFLINE STUB proposal for {d.name}; `--accept` without --ids "
              "will refuse to file its children", file=sys.stderr)
        _stub_split(d)
    if not (d / split.PROPOSAL).exists():
        print(f"split: the splitter produced no {split.PROPOSAL} in {d}", file=sys.stderr)
        return 1
    print(f"{d / split.PROPOSAL}")
    return 0


def _stub_split(d: Path) -> None:
    """Offline placeholder: a two-child proposal, the second DEPENDING on the first.

    Deliberately not two independent children: a stub whose output produced a single wave
    would let the round-trip test pass without ever exercising the label→id rewrite, which
    is the part of `--accept` most worth proving.
    """
    (d / split.PROPOSAL).write_text(
        "<!-- pdca:split-proposal v1 -->\n"
        # Provenance that SURVIVES the process boundary (#466): `--accept` runs in a
        # different process from `do_split`, where an in-memory "this was a stub" flag
        # could not reach it, and this proposal is otherwise byte-identical in shape to
        # a real splitter's output. `split.is_stub_proposal` reads this back.
        "<!-- pdca:split-proposal-stub -->\n"
        f"# Split proposal — {d.name}\n\n## Wave sketch\n\n"
        "child-2 stacks on child-1 (stub).\n\n"
        "<!-- pdca:child child-1 -->\n"
        "- **Slug:** stub-child-one\n"
        "- **Defect / goal:** the first independently shippable outcome\n"
        "- **Success criterion:** it ships alone\n"
        "- **Test file:** tests/test_one.py\n"
        "- **Difficulty:** low\n"
        "<!-- pdca:end child-1 -->\n\n"
        "<!-- pdca:child child-2 -->\n"
        "- **Slug:** stub-child-two\n"
        "- **Defect / goal:** the second, which builds on the first\n"
        "- **Success criterion:** it ships after child-1\n"
        "- **Test file:** tests/test_two.py\n"
        "- **Difficulty:** low\n"
        "- **Depends on:** child-1\n"
        "<!-- pdca:end child-2 -->\n",
        encoding="utf-8")


def select_builder(d: Path, cfg: Config, n: int) -> LeafConfig:
    """Pick the Do builder backend for bundle ``d`` on attempt ``n`` (issues #134/#135/#167).

    Layers over the default ``[leaves.builder]`` (each later one wins):
      1. **Variant pick** — the brief may name a backend **explicitly** via
         ``- **Do model:** <name>`` (#167): the first ``[[leaves.builder_variant]]`` whose
         ``model`` matches is used, overriding the ``when`` routing. Otherwise the first
         variant whose ``when`` matches the brief wins (#134, e.g. difficulty=high).
         Default-open: no explicit name and no ``when`` match keeps the default builder.
      2. **Escalation ladder (#135)** — the entry with the highest ``min_iteration`` ≤ ``n``
         **overrides the variant**, so a bundle that iterates escalates regardless of its
         self-reported difficulty (a hard bundle mis-rated "low" can't loop forever on an
         underpowered executor)."""
    builder = cfg.builder
    spec = _explicit_model_variant(d, cfg) or _routed_variant(d, cfg)  # #167 then #134
    if spec is not None:
        builder = _leaf_from_spec(spec, cfg.builder)
    chosen = -1
    for spec in cfg.builder_escalation:  # escalation OVERRIDES the variant pick (#135)
        threshold = int(spec.get("min_iteration", 0))
        if chosen < threshold <= n:
            chosen = threshold
            builder = _leaf_from_spec(spec, cfg.builder)
    return builder


def _argv_pinned(argv: list[str], token: str) -> str | None:
    """The value ``token`` is pinned to in ``argv``, or ``None`` when ``token`` is absent.

    Both spellings a CLI accepts: the separate pair (``["--model", "opus"]``) and the
    ``=``-joined form (``"--model=opus"``, ``"model_reasoning_effort=low"``). The match
    on ``token`` is EXACT — equality, or the ``token=`` prefix — never a substring: a
    family whose model flag is ``-m`` (codex, families.py:103) must not read its model
    out of an unrelated ``--model-info``-style argument. ``_mapped_argv``'s own dedup
    probe is deliberately looser (``probe in a``, :161); being strict here only ever
    costs a fallback to the leaf's key, which is the safe direction to be wrong in."""
    for i, a in enumerate(argv):
        if a == token:
            return argv[i + 1] if i + 1 < len(argv) else ""
        if a.startswith(token + "="):
            return a.split("=", 1)[1]
    return None


def _effective_tier(leaf: LeafConfig, profile: families.FamilyProfile) -> tuple[str, str]:
    """The (model, effort) that will ACTUALLY run ``leaf`` — for telemetry (issue #356).

    Same precedence as :func:`_mapped_argv`, which is what decides what actually reaches
    the CLI: "explicit argv is the escape hatch and always wins", so a flag already in
    ``argv`` pins the value and the leaf's ``model`` / ``effort`` key is never added.
    Reading those keys instead would name the tier that was *requested* — a leaf with
    opus/high whose argv pins sonnet/low **runs** sonnet/low, and the sidecar exists to
    calibrate what ran. Neither set ⇒ ``""``: the CLI picks its own default and the
    harness must not guess it."""
    model = _argv_pinned(leaf.argv, profile.model_flag) if profile.model_flag else None
    effort = None
    if profile.effort_argv:
        rendered = [a.format(effort=leaf.effort) for a in profile.effort_argv]
        # The probe _mapped_argv derives (:161), so the two agree on which flag the
        # family's effort mapping owns: a "--effort"-style flag, or the key of a
        # "-c key=value" pair. Independent of the effort VALUE, so it resolves an
        # argv-pinned effort even when the leaf sets no `effort` key at all.
        probe = rendered[0] if rendered[0].startswith("--") else rendered[-1].split("=", 1)[0]
        effort = _argv_pinned(leaf.argv, probe)
    return (leaf.model if model is None else model,
            leaf.effort if effort is None else effort)


def _record_loop_attempt(d: Path, n: int, builder: LeafConfig, cfg: Config) -> None:
    """Append this Do attempt to ``loop-telemetry.json`` (issue #135) so iterations-to-pass
    and which backend ran each pass are visible. Loop cost ≈ plan + iterations×review (an
    iterate re-runs builder *and* the frontier reviewer), so the attempt count is the
    go/no-go metric for adopting a cheaper local executor. The file persists across
    iterations (it is not archived), so it accumulates. Best-effort: never break Do.

    ``builder`` / ``family`` alone cannot answer that question for a ladder that climbs
    within ONE vendor (sonnet/high → opus/xhigh → opus/max — the shape the shipped
    ``[[leaves.builder_escalation]]`` example suggests): every tier writes the identical
    ``claude``/``claude`` pair. So the attempt also records the EFFECTIVE model and effort
    — what will run, after argv precedence, not what was configured (:_effective_tier).
    ``n`` / ``builder`` / ``family`` keep their shape and meaning (#200 reads ``family``)."""
    path = d / "loop-telemetry.json"
    data: dict = {"attempts": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            loaded = None
        # Only adopt a well-shaped prior file; a hand edit / older writer that left a
        # top-level array (or a non-list `attempts`) must not abort Do via AttributeError —
        # this sidecar is best-effort. Anything else is replaced with a fresh dict.
        if isinstance(loaded, dict) and isinstance(loaded.get("attempts"), list):
            data = loaded
    label = builder.argv[0] if builder.argv else builder.mode
    try:
        model, effort = _effective_tier(builder, cfg.profile(builder))
    except Exception:  # noqa: BLE001 — e.g. a [families.*] effort_argv carrying an
        model, effort = "", ""  # unknown placeholder: record nothing, never break Do
    data["attempts"].append({"n": n, "builder": label, "family": builder.family,
                             "model": model, "effort": effort})
    data["iterations_to_pass"] = len(data["attempts"])
    try:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def do_build(d: Path, cfg: Config) -> None:
    # Route the builder FIRST, then dispatch on the SELECTED backend's mode — a variant /
    # escalation entry may set its own mode, so keying the command-vs-stub decision on
    # cfg.builder.mode would run a command variant as a stub (or vice versa) (#134).
    n = attempt_no(d)
    builder = select_builder(d, cfg, n)  # escalate-on-iterate (#135); difficulty (#134)
    target = None
    if builder.mode == "command":
        # The hold (#976) comes before ANY of Do: a refused Do clears no log, counts no
        # attempt and launches nothing, so it writes no record but its one stderr line.
        _hold_before_do(d)
        # So do (#1029) a brief that names no target checkout, one that holds the instance or
        # — with no lane to come — one the builder may not edit in place, and a git redirect
        # left in the target's metadata: refused before `worktree.ensure` runs any git. The
        # lane's own state is checked once the lane lock is held (`_do_build_command`): until
        # then, whoever holds that lock may be part-way through making it.
        target = _target_checkout(d, cfg)
        _git_hold_before_do(d, cfg, target, lane=False)
        # …and (#1054) a claude builder whose seed could not hold: an argv that could undo
        # it, one that would not run headless, a flow variable that keeps it from loading or
        # its hooks from running, an instance config that could never be seeded, or a host
        # where its sandbox cannot start (#950's probe) — before the lane lock and any git.
        _builder_sandbox_hold(d, cfg, builder)
    # Clear a stale tail from a prior attempt before EITHER backend runs — an iterate-do
    # archives it with its attempt, but a rebuild that didn't archive (a resumed run, a
    # backend switched to stub) would otherwise leave a log at the top level that describes
    # a failure this build never had (#280 review).
    error_log = d / BUILD_ERROR_LOG
    error_log.unlink(missing_ok=True)
    (d / BUILD_MEMORY_LOG).unlink(missing_ok=True)  # same staleness rule (#280 review)
    if builder.mode != "command":
        _stub_build(d, cfg)
        return
    # The capture wraps the WHOLE of Do — its SETUP as well as the leaf invocation. Do can
    # die before the leaf ever launches, and the most likely way is `worktree.ensure`, which
    # deliberately raises WorktreeError when the target's base ref doesn't resolve (#235,
    # fail-closed — it refuses to run Do in the operator's primary checkout). In a wave batch
    # that is precisely what an unpushed folded base looks like. Wrapping only `_invoke` left
    # those failures with NO bundle-local trace at all — worse than before, since the stale
    # log was already cleared above — so a post-mortem was back to terminal scrollback for the
    # one failure mode most likely to hit a whole wave (#286 review).
    # What the command path got to, for the report: `owned`, `staging` (#976); and for the
    # lane's put-back, `base`, `launch`, `spawned` (#1052).
    run: dict = {}
    try:
        # The lane lock (#296 review) spans ensure + the whole builder invocation, so an
        # out-of-band gate read can never reconstruct the lane under the builder's feet
        # (it fails closed "lane busy" instead). Blocking: Do waits out a transient gate.
        with worktree.lane_lock(d, cfg, wait=True):
            _do_build_command(d, cfg, builder, n, run=run, target=target)
    except Exception as exc:  # noqa: BLE001 — capture, then re-raise for the caller
        try:
            # The log was cleared above, so one that exists now was written during THIS Do
            # — by the retry wrapper, attempt by attempt (#540). Overwriting it with one
            # record would destroy the post-mortem the retries built (#537). What is left
            # for this capture is a Do that died AROUND the leaf (`worktree.ensure`, the
            # lane lock, a refused copy-in), which otherwise has nothing bundle-local at all.
            if error_log.exists():
                print(f"leaves: {d.name} — Do failed; the builder's per-attempt record is "
                      f"in {BUILD_ERROR_LOG}", file=sys.stderr)
            else:
                error_log.write_text(_format_leaf_attempt(exc, 1), encoding="utf-8")
                print(f"leaves: {d.name} — Do failed; captured the error tail in "
                      f"{BUILD_ERROR_LOG}", file=sys.stderr)
        except OSError:
            pass  # never let error-capture mask the real failure
        with contextlib.suppress(Exception):  # …nor may the report of what it left
            _report_failed_do(d, run.get("staging"), run.get("owned", ()),
                              refused=isinstance(exc, DoRefused))
        raise


# ----------------------------------------------------------------------------
# Only the driver brings Do's outputs into the bundle (#976, of #919): a bundle file counts
# as evidence only if the beat that owns it wrote it (`state.EVIDENCE_OWNERS`). A command
# builder writes into an output directory of its own; after it exits 0 the driver copies
# the Do-owned names in (`_bring_in`); a Check- or sign-off-owned file in the bundle stops
# Do. Only a claude builder under its seeded sandbox is kept out of the bundle (#1054); no
# other is (#977), so the driver compares the bundle with a listing taken just before
# launch, takes out what it planted and puts back, from bytes it holds in memory, what it
# changed (#920) — in this bundle. Other bundles are only compared, for an unconfined
# builder, and a change there named and refused, never undone (`_siblings_changed`, #1038).
# ----------------------------------------------------------------------------
#: The environment variable a command builder reads its output directory from.
DO_OUTPUT_ENV = "PDCA_DO_OUTPUT"
#: ``<instance>.pdca-do/<bundle>-XXXXXXXX``, beside the instance root.
DO_OUTPUT_SUFFIX = ".pdca-do"
#: Prefixes of copy-in's temporary/backup files, of an entry being taken out, and of the
#: entry a put-back builds before renaming it into place (#920): unowned.
_COPY_IN_PREFIX = ".pdca-copy-in-"
_REMOVING_PREFIX = ".pdca-removing-"
_PUT_BACK_PREFIX = ".pdca-put-back-"
#: What Do holds in memory to put an entry back (#920): a file over the first is held by
#: its fingerprint only and counts for nothing; past the second, in all, neither is the
#: entry that would cross it nor any entry after it (:func:`_take_hold`).
_HOLD_FILE_MAX = 1 << 20
_HOLD_TOTAL_MAX = 64 << 20
#: What the driver writes into the bundle WHILE the builder runs: the retry wrapper's logs.
_WRAPPER_WRITES = frozenset(name.casefold() for name in (BUILD_ERROR_LOG, BUILD_MEMORY_LOG))
#: The names whose presence makes a bundle read past PLANNED (`state.state`).
_PAST_PLAN = frozenset({"patch.diff", state.CLOSE_MARKER.casefold()})


class DoRefused(RuntimeError):
    """Do would not start, or would not bring the builder's output in (#976). The one line
    naming the files is printed first and kept as ``output``; the message names no path, so
    ``flow._isolate`` prints no second line naming them."""

    def __init__(self, line: str) -> None:
        super().__init__("Do refused — the reason is the 'Do refused' line printed above")
        self.output = line


class _RetryHalt(BaseException):
    """Raised by Do's prompt callback to stop the retry wrapper before it spawns attempt
    ``attempt``: the bundle could not be shown to read as it did at launch
    (:meth:`_Hold.before_retry`, #920), the lane's git or HEAD (#1052) or, for an unconfined
    builder, another bundle (:func:`_siblings_changed`, #1038) changed, a claude builder's
    seed no longer reads back as the driver wrote it (:func:`_seed_changed`, #1054), or a
    codex builder's ``TMPDIR`` could not be made afresh (:func:`_fresh_builder_tmp`,
    #1031). A ``BaseException``, so the wrapper's ``except
    Exception`` neither records it as the builder's failure nor settles the record (its
    retry and settlement rules stay as they are for every caller); :func:`_do_build_command`
    turns it into the one refusal."""

    def __init__(self, attempt: int) -> None:
        super().__init__(attempt)
        self.attempt = attempt


def _refuse(d: Path, reason: str) -> DoRefused:
    """Print the one line saying why Do will not go on, and return the error to raise."""
    line = f"leaves: {d.name} — Do refused: {reason}"
    print(line, file=sys.stderr, flush=True)
    return DoRefused(line)


def _hold_before_do(d: Path) -> None:
    """Refuse to start Do while a Check- or sign-off-owned file that an iterate archives
    sits in the bundle (:func:`state.later_beat_evidence`). Its presence is the hold and
    moving it out the release; an unlistable bundle refuses too."""
    try:
        held = state.later_beat_evidence(d)
    except OSError as exc:
        raise _refuse(d, f"cannot list the bundle ({json.dumps(str(exc))}); the builder was "
                         "not started.") from exc
    if held:
        raise _refuse(d, f"the bundle holds files only Check or sign-off may write: "
                         f"{json.dumps(held)}; a Do beside them could make it read past "
                         "Check. The builder was not started; a re-run is refused until "
                         f"they are moved out of {json.dumps(str(d))}.")


def _mine(name: str) -> bool:
    """True if bundle path ``name`` may be Do's: a top-level name no other beat owns, or a
    nested one under a first part no beat owns (:data:`state.EVIDENCE_OWNERS`)."""
    parts = Path(name).parts
    owners = state.evidence_owners(parts[0])
    return not (owners if len(parts) > 1 else owners - {state.OWNER_DO})


def _do_owned_names(d: Path) -> list[str]:
    """What copy-in may bring into bundle ``d``, ``patch.diff`` LAST: the ``do`` rows of
    :data:`state.EVIDENCE_OWNERS` and the brief's test path(s), bundle-relative (one that is
    absolute or climbs out with ``..`` is dropped). Read once per Do, before the builder
    starts: the brief is a bundle file the builder could rewrite. A test path another beat
    owns stays in the list, so copy-in refuses a copy of it (:func:`_dest_refusal`); it
    never leaves that beat's entry out of what Do audits and holds (:func:`_left_to_do`)."""
    names = [n for n, owner in state.EVIDENCE_OWNERS.items() if owner == state.OWNER_DO]
    names += [t.as_posix() for t in brief.test_files(d / "brief.md")
              if not (t.is_absolute() or ".." in t.parts)]
    return [n for n in dict.fromkeys(names) if n != "patch.diff"] + ["patch.diff"]


def _left_to_do(name: str, owned: list[str]) -> bool:
    """True if bundle entry ``name`` is a path of ``owned`` that may be Do's (:func:`_mine`):
    only such a path is left out of what Do audits and holds (#920). A test path the brief
    names that another beat owns — ``./brief.md`` or ``.//notes.json``, which ``owned``
    holds as ``brief.md`` / ``notes.json`` — is still that beat's: audited, held, put back."""
    return name in owned and _mine(name)


def _output_base(cfg: Config) -> Path:
    """``<instance>.pdca-do``: beside the instance root, so outside every bundle in it."""
    root = Path(os.path.abspath(cfg.root))
    return root.parent / f"{root.name}{DO_OUTPUT_SUFFIX}"


def _new_output_dir(d: Path, cfg: Config, wt: Path | None) -> Path:
    """A fresh output directory for this Do, outside the bundle and the worktree; the
    retries of this Do reuse it (#537). Returned as its real path, read before launch:
    copy-in takes files only from there, so a later link in its place leads nowhere."""
    base = _output_base(cfg)
    for _ in range(3):
        try:
            base.mkdir(exist_ok=True)
            out = Path(os.path.realpath(tempfile.mkdtemp(prefix=f"{d.name}-", dir=base)))
            break
        except FileNotFoundError:
            continue  # another Do removed the emptied parent in between: make it again
    else:
        raise RuntimeError(f"could not create the builder's output directory under {base}")
    for label, protected in (("bundle", d), ("worktree", wt)):
        if protected is not None and out.is_relative_to(os.path.realpath(protected)):
            shutil.rmtree(out, ignore_errors=True)
            raise RuntimeError(f"the builder's output directory {out} would lie inside the "
                               f"{label} {protected}; move the instance or the target "
                               "checkout so they do not nest, then re-run")
    return out


class _Seed(NamedTuple):
    """What the driver itself put into a claude builder's output directory before launch
    (#1054), as :func:`_seed_record` read it then: each entry by its path under the
    directory, with what :func:`_content` read there; and the tool cache it made
    (``scratch``), whose contents are what the builder's tools cached, no work of its own."""
    entries: dict[str, tuple]
    scratch: frozenset[str] = frozenset()


def _output_entries(out: Path, skip: frozenset[str] = frozenset()):
    """Every entry under ``out`` as ``(its path under out, its path)``, links not followed,
    none at or under an entry of ``skip``. Raises ``OSError`` when a directory in it cannot be
    listed: what it cannot see is never read as nothing there."""
    stack = [""]
    while stack:
        rel = stack.pop()
        with os.scandir(out / rel if rel else out) as found:
            listed = sorted(found, key=lambda e: e.name)
        for entry in listed:
            name = f"{rel}/{entry.name}" if rel else entry.name
            if name in skip:
                continue
            yield name, Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                stack.append(name)


def _seed_record(out: Path, wrote: dict[str, bytes],
                 scratch: frozenset[str] = frozenset()) -> _Seed:
    """What the driver seeded in output directory ``out`` for this Do, read back once it is
    written and before the builder starts: what :func:`_builder_left` later counts as the
    driver's. ``wrote`` holds each file the driver wrote there, by its path under ``out``, with
    the bytes it wrote. Each must read back as a regular file holding exactly those bytes, and
    each directory above one as a directory; else ``OSError``, and the builder is not started.
    Only those entries are recorded: no other is ever taken for the driver's. ``scratch``
    names the entries recorded as there but not read into (the tool cache)."""
    made = set(wrote)
    for rel in wrote:
        parts = rel.split("/")
        made.update("/".join(parts[:i]) for i in range(1, len(parts)))
    entries = {rel: _content(path, False) for rel, path in _output_entries(out, scratch)
               if rel in made}
    for rel in sorted(made):
        got, path = entries.get(rel), out / rel
        if rel in wrote:
            data = wrote[rel]
            if got is None or got[:3] != ("file", len(data), hashlib.sha256(data).hexdigest()):
                said = ("is not there" if got is None else "cannot be read" if got == ("?",)
                        else "is not a regular file" if got[0] != "file"
                        else "holds other bytes than were written")
                raise OSError(f"{path} {said}")
        elif got is None or not stat.S_ISDIR(os.lstat(path).st_mode):
            raise OSError(f"{path} is not the directory the driver made")
    return _Seed(entries, scratch)


def _builder_left(out: Path, seed: _Seed | None = None) -> bool:
    """Whether a Do's output directory holds anything the driver did not put there for THIS
    Do (``seed``, #1054): an entry it did not seed, or one it seeded that reads otherwise now —
    but nothing inside the tool cache it made. With no ``seed`` (the driver seeded nothing: a
    builder of any family but claude) every entry is the builder's, a ``.claude/`` of its own
    included. Raises ``OSError`` when a directory in it cannot be listed."""
    entries = seed.entries if seed is not None else {}
    for rel, path in _output_entries(out, seed.scratch if seed is not None else frozenset()):
        if rel not in entries or _content(path, False) != entries[rel]:
            return True
    return False


def _seed_changed(out: Path, seed: _Seed) -> str:
    """What of the seed in a claude builder's output directory ``out`` no longer reads back as
    :func:`_seed_record` recorded it, or ``""`` (#1054): a file the driver seeded that is not
    there, cannot be read, or reads otherwise now (other bytes, another type, other permission
    bits), or a directory above one that is not that directory now. Read again right before
    EACH attempt is spawned: Claude Code reads its settings, its agent and the guard hook afresh
    at every spawn, and an attempt before it may have changed them (it can with no sandbox, or
    through a command the sandbox exempts), so a retry would run on that attempt's seed, not
    the driver's. Never raises."""
    for rel, was in sorted(seed.entries.items()):
        path = out / rel
        now = _content(path, False)
        if now != was:
            return (f"{json.dumps(str(path))} " + ("is not there" if not os.path.lexists(path)
                                                   else "cannot be read" if now == ("?",)
                                                   else "reads otherwise than it was seeded"))
    return ""


def _drop_output_dir(cfg: Config, out: Path, *, only_if_empty: bool = False,
                     seed: _Seed | None = None) -> None:
    """Remove a Do's output directory once nothing in it is needed, and the shared parent
    once that is empty. Never raises: a leftover is only clutter, and must not turn a Do
    that reached BUILT into a failed one. ``only_if_empty`` keeps it when it holds anything
    the builder left (:func:`_builder_left`): what the driver seeded there itself for this Do
    (``seed``, #1054) is no work of the builder's, and counts as nothing."""
    try:
        if only_if_empty and _builder_left(out, seed):
            return  # it holds the builder's work: kept for the report
        shutil.rmtree(out)
    except Exception:  # noqa: BLE001 — e.g. a deep tree's RecursionError (3.11)
        return
    with contextlib.suppress(OSError):
        _output_base(cfg).rmdir()  # only succeeds when empty


def _content(p: Path, follow: bool) -> tuple:
    """A regular file's size, content hash and permission bits, read from ONE open file
    (through a link if ``follow``), so it cannot be swapped between the check and the read;
    else its type and permission bits. The bits count (#920): a ``chmod`` alone — a
    ``0o600`` ``notes.json`` made readable to all — changes what a reader gets."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)  # a FIFO must not block the driver
    flags |= getattr(os, "O_BINARY", 0)  # Windows: the bytes as they are, not text (#920)
    try:
        fd = os.open(p, flags if follow else flags | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return ("?",)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ("other", stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode))
        h = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            h.update(chunk)
        return ("file", st.st_size, h.hexdigest(), stat.S_IMODE(st.st_mode))
    except OSError:
        return ("?",)
    finally:
        os.close(fd)


def _fingerprint(p: Path) -> tuple:
    """What one bundle entry IS, to tell whether the builder changed it: for it and each
    entry under it, a file's size, content hash and permission bits, a link's target AND
    the content a reader gets through it, a directory's mark and permission bits, or
    ``gone`` / ``?``. Walked with a stack, not recursion, so no depth of directories makes
    it raise; it never enters a linked one."""
    found: list[tuple] = []
    todo = [p]
    while todo:
        q = todo.pop()
        rel = str(q)[len(str(p)):]
        try:
            st = os.lstat(q)
            if stat.S_ISDIR(st.st_mode):
                todo += [q / n for n in sorted(os.listdir(q), reverse=True)]
                found.append((rel, "dir", stat.S_IMODE(st.st_mode)))
            elif stat.S_ISLNK(st.st_mode):
                found.append((rel, "link", os.readlink(q), _content(q, True)))
            else:
                found.append((rel, *_content(q, False)))
        except FileNotFoundError:
            found.append((rel, "gone"))
        except OSError:
            found.append((rel, "?"))
    return tuple(found)


def _audited(name: str) -> bool:
    """True for a top-level bundle entry a beat other than Do owns, bar the logs the retry
    wrapper writes while the builder runs: the builder must leave it as it found it."""
    return (name.casefold() not in _WRAPPER_WRITES
            and bool(state.evidence_owners(name) - {state.OWNER_DO}))


def _bundle_listing(d: Path, owned: list[str]) -> dict[str, tuple]:
    """The pre-launch listing: each audited top-level entry of bundle ``d``, and each path
    of ``owned`` that may be Do's, with its :func:`_fingerprint`. Raises ``OSError`` when
    the bundle cannot be listed."""
    listing = {name: _fingerprint(d / name) for name in os.listdir(d) if _audited(name)}
    return listing | {n: _fingerprint(d / n) for n in owned if _mine(n)}


class _Audit(NamedTuple):
    """What :func:`_audit_bundle` found in a bundle the builder had access to."""
    held: list[str]     # Check/sign-off files that hold the next Do back; left in place
    planted: list[str]  # audited entries that appeared; taken out
    changed: list[str]  # audited entries there at launch that changed or went; put back
    direct: list[str]   # Do-owned paths written straight into the bundle; taken out


def _audit_bundle(d: Path, before: dict[str, tuple], owned: list[str],
                  copied: list[str] = ()) -> _Audit:
    """Compare bundle ``d`` with its pre-launch listing ``before`` (#976). *planted*: an
    audited entry not there at launch (no beat that runs during Do writes one), or a
    changed rubric snapshot, which the next Do makes again once it is gone (`rubric.load`);
    *changed*: any other entry there at launch that differs or is gone, which the caller
    puts back from Do's hold (:meth:`_Hold.settle`, #920); *direct*: a path of ``owned``
    that copy-in did not bring (``copied``) and that appeared or changed. Raises ``OSError``
    when the bundle cannot be listed."""
    names = sorted(os.listdir(d))
    held = state.later_beat_evidence(d, names)
    audited = [n for n in names if n not in held and _audited(n)]
    planted = [n for n in audited if n not in before]
    changed = [n for n in audited if n in before and _fingerprint(d / n) != before[n]]
    planted += [n for n in changed if n.casefold() == rubric_mod.SNAPSHOT.casefold()]
    changed = [n for n in changed if n not in planted]
    changed += [n for n in before if not _left_to_do(n, owned) and n not in names]
    direct = [n for n in owned if _mine(n) and n not in copied and os.path.lexists(d / n)
              and _fingerprint(d / n) != before.get(n)]
    return _Audit(held, planted, changed, direct)


def _audit_known(d: Path, before: dict[str, tuple], owned: list[str]) -> _Audit:
    """:func:`_audit_bundle` for a bundle that cannot be listed (#920): each entry of the
    pre-launch listing ``before`` is read again by its name — so what changed there is still
    found, and put back — as are the Do-owned paths and the close marker. A plant or a
    Check/sign-off file under any other name cannot be found without a listing: the caller
    names the bundle as unlisted. Never raises an ``Exception``."""
    changed = [n for n in before
               if not _left_to_do(n, owned) and _fingerprint(d / n) != before[n]]
    planted = [n for n in changed if _is_snapshot(n) and os.path.lexists(d / n)]
    if state.CLOSE_MARKER not in before and os.path.lexists(d / state.CLOSE_MARKER):
        planted.append(state.CLOSE_MARKER)
    direct = [n for n in owned if _mine(n) and os.path.lexists(d / n)
              and _fingerprint(d / n) != before.get(n)]
    return _Audit([], planted, [n for n in changed if n not in planted], direct)


def _audit_or_known(d: Path, before: dict[str, tuple],
                    owned: list[str]) -> tuple[_Audit, Exception | None]:
    """:func:`_audit_bundle`, or — when the bundle cannot be listed — :func:`_audit_known`
    and why it could not be listed (#920). Never raises an ``Exception``."""
    try:
        return _audit_bundle(d, before, owned), None
    except Exception as exc:  # noqa: BLE001 — whatever stops the listing, read by name
        return _audit_known(d, before, owned), exc


def _scrub_planted(d: Path, planted: list[str]) -> tuple[list[str], list[str]]:
    """Take ``planted`` back out of bundle ``d``; returns ``(removed, stuck)``, never raises.
    Each entry is first RENAMED to an unowned ``.pdca-removing-…`` name, so it stops
    counting at once whatever it is, then deleted. ``stuck`` could not even be renamed —
    nor is one under a directory that is a link: the driver never removes through one."""
    removed: list[str] = []
    stuck: list[str] = []
    for name in planted:
        aside = d / f"{_REMOVING_PREFIX}{os.urandom(8).hex()}"
        try:
            if any(not stat.S_ISDIR(_lmode(d / p)) for p in list(Path(name).parents)[:-1]):
                raise PermissionError("a directory above it is a link")
            os.rename(d / name, aside)
        except FileNotFoundError:
            continue
        except OSError:
            stuck.append(name)
            continue
        removed.append(name)
        _delete_aside(aside)
    return removed, stuck


def _lmode(p: Path) -> int:
    """The mode of ``p`` itself (a link's, not its target's); 0 when it cannot be read."""
    try:
        return os.lstat(p).st_mode
    except OSError:
        return 0


def _odd_past_plan(d: Path, names: list[str]) -> list[str]:
    """The ``patch.diff`` / close marker entries of ``names`` that are no regular file — a
    directory, a link — which copy-in must not paper over (fail-closed)."""
    return [n for n in names if n.casefold() in _PAST_PLAN and not stat.S_ISREG(_lmode(d / n))]


# ----------------------------------------------------------------------------
# Putting back what the builder changed (#920). The audit names an entry that was there at
# launch and changed or went; Do's hold puts it back from bytes read into driver memory with
# the pre-launch listing — nothing the builder can write — and counts it put back only once
# it reads as that listing says it did. At the end of Do and before each retry.
# ----------------------------------------------------------------------------
#: One node of a held entry: its path below the entry (``""`` for the entry itself), its
#: mode, and its bytes — ``None`` for a directory. A parent comes before its children.
_HeldNode = tuple[str, int, "bytes | None"]


def _is_snapshot(name: str) -> bool:
    """True for the rubric snapshot, which is never put back: the next Do makes it again."""
    return name.casefold() == rubric_mod.SNAPSHOT.casefold()


def _delete_aside(aside: Path) -> None:
    """Delete an entry moved aside under an unowned name; a leftover is named, never raised."""
    try:
        if stat.S_ISDIR(_lmode(aside)):
            shutil.rmtree(aside)
        else:
            aside.unlink()
    except Exception as exc:  # noqa: BLE001 — e.g. a deep tree's RecursionError (3.11)
        print(f"leaves: {aside.parent.name} — could not delete {json.dumps(aside.name)} "
              f"({json.dumps(str(exc))}); under that name it is not state, delete it by hand.",
              file=sys.stderr)


def _swap_in(tmp: Path, p: Path, stranded: list[Path]) -> None:
    """Rename ``tmp``, beside ``p``, to ``p``: in one step over a file or a link. A directory
    at ``p``, or anything there when ``tmp`` is a directory, is first moved aside to an
    unowned name and deleted once ``tmp`` is in. However the rename is stopped — a failure,
    or an interrupt between the two renames — what was at ``p`` is moved back rather than
    leave it missing. When it cannot be moved back, its aside name goes into ``stranded``,
    so the line can say where the builder's version is (#920). Raises what stopped it."""
    aside = None
    try:
        if os.path.lexists(p) and (stat.S_ISDIR(_lmode(p)) or stat.S_ISDIR(_lmode(tmp))):
            aside = p.with_name(f"{_REMOVING_PREFIX}{os.urandom(8).hex()}")
            os.rename(p, aside)
        os.replace(tmp, p)
    except BaseException:
        if aside is not None and os.path.lexists(aside):
            if os.path.lexists(tmp):  # it never went in: the builder's version goes back
                if not os.path.lexists(p):
                    with contextlib.suppress(OSError):
                        os.rename(aside, p)
                if os.path.lexists(aside):
                    stranded.append(aside)
            else:  # it went in just before an interrupt: the aside is only what it replaced
                _delete_aside(aside)
        raise
    if aside is not None:
        _delete_aside(aside)


def _give_mode(fh, p: Path, mode: int) -> None:
    """Give ``p``, a new file open as ``fh``, the permission bits ``mode``: through the open
    file where there is ``os.fchmod``, else by its path (Windows has no ``os.fchmod``
    before Python 3.13, #920)."""
    if hasattr(os, "fchmod"):
        os.fchmod(fh.fileno(), mode)
    else:
        os.chmod(p, mode)


def _put_back_file(p: Path, want: bytes, mode: int, stranded: list[Path]) -> bool:
    """Make ``p`` the regular file holding ``want`` again (#920), with ``mode``. Written
    under a short name, random per call and never derived from ``p``'s, beside it
    (``open(…, "xb")``, which neither follows nor reuses an entry there), then renamed over
    it with ``os.replace`` (:func:`_swap_in`, which fills ``stranded``). True once it is in
    place; never raises an ``Exception``: a put-back that fails is named, not raised."""
    tmp = p.with_name(f"{_PUT_BACK_PREFIX}{os.urandom(6).hex()}")
    made = False
    try:
        with open(tmp, "xb") as fh:
            made = True
            fh.write(want)
            _give_mode(fh, tmp, mode)
        _swap_in(tmp, p, stranded)
        return True
    except BaseException as exc:
        if made:
            with contextlib.suppress(OSError):
                tmp.unlink()
        if not isinstance(exc, Exception):
            raise
        return False


def _put_back_tree(p: Path, nodes: list[_HeldNode], stranded: list[Path]) -> bool:
    """Make ``p`` the directory ``nodes`` describe again, whole (#920): each directory and
    file in it as held and nothing else, built under a short name, random per call, beside
    it, then renamed into place (:func:`_swap_in`, which fills ``stranded``) — so nothing is
    written through what the builder left there (a link, a file, a changed tree). True once
    it is in place; never raises an ``Exception``."""
    tmp = p.with_name(f"{_PUT_BACK_PREFIX}{os.urandom(6).hex()}")
    made = False
    try:
        dirs: list[tuple[Path, int]] = []
        for rel, mode, data in nodes:  # a parent before its children
            q = tmp / rel
            if data is None:
                q.mkdir(mode=0o700)
                made = True
                dirs.append((q, mode))
            else:
                with open(q, "xb") as fh:
                    fh.write(data)
                    _give_mode(fh, q, mode)
        for q, mode in reversed(dirs):  # innermost first, once nothing more goes into it
            os.chmod(q, mode)
        _swap_in(tmp, p, stranded)
        return True
    except BaseException as exc:
        if made and os.path.lexists(tmp):
            _delete_aside(tmp)
        if not isinstance(exc, Exception):
            raise
        return False


def _entry_nodes(p: Path) -> tuple[list[tuple[str, int, int | None]], bool]:
    """The real directories and regular files of bundle entry ``p`` as ``(path below it,
    mode, size)`` — size ``None`` for a directory — a parent before its children; and
    whether that is all of it: False when something in it is no regular file or real
    directory (a link, a FIFO) or a directory in it cannot be listed. Walked with a stack,
    not recursion, as :func:`_fingerprint` is."""
    nodes: list[tuple[str, int, int | None]] = []
    whole = True
    todo = [""]
    while todo:
        rel = todo.pop()
        try:
            st = os.lstat(p / rel)
            if stat.S_ISDIR(st.st_mode):
                nodes.append((rel, stat.S_IMODE(st.st_mode), None))
                todo += [f"{rel}/{n}" if rel else n
                         for n in sorted(os.listdir(p / rel), reverse=True)]
            elif stat.S_ISREG(st.st_mode):
                nodes.append((rel, stat.S_IMODE(st.st_mode), st.st_size))
            else:
                whole = False
        except OSError:
            whole = False
    return nodes, whole


def _read_held(p: Path) -> bytes:
    """The bytes of regular file ``p``, read from ONE open file that follows no link, does
    not block on a FIFO and, on Windows, is read as bytes, not text. Raises ``OSError`` when
    it cannot be read, or is no longer a regular file of at most :data:`_HOLD_FILE_MAX`
    bytes."""
    fd = os.open(p, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{p.name} is no longer a regular file")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(fd, 1 << 20):
            size += len(chunk)
            if size > _HOLD_FILE_MAX:
                raise OSError(f"{p.name} grew past {_HOLD_FILE_MAX} bytes as it was read")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


class _Hold:
    """What one Do holds to put back what its builder changes in the bundle (#920): the
    launch bytes of each audited entry that can be held (:func:`_take_hold`), in driver
    memory only. ``restored`` / ``lost``: the entries this Do has put back / found changed
    and could not put back so far; ``removed``: what an attempt planted that was taken out
    before a retry. All three are carried to the end of Do — so a Do one attempt of which
    changed or planted anything is refused even when a later attempt was clean.
    ``stranded``: for an entry of ``lost``, the unowned name in the bundle where its put-back
    moved the builder's version and could not move it back from — kept, however many times
    the entry is settled again, until it is back. ``stopped``: an interrupt that landed
    inside a put-back; once the line naming what is left is out, the caller raises it
    (:meth:`raise_stopped`)."""

    def __init__(self, held: dict[str, list[_HeldNode]]) -> None:
        self.held = held
        self.restored: list[str] = []
        self.lost: list[str] = []
        self.removed: list[str] = []
        self.stranded: dict[str, str] = {}
        self.stopped: BaseException | None = None

    def settle(self, d: Path, before: dict[str, tuple], changed: list[str]) -> None:
        """Put back each entry of ``changed`` that is held; it counts as put back only once
        it reads as the pre-launch listing ``before`` says it did, and is ``lost`` otherwise,
        as is an entry held by fingerprint only. The rubric snapshot is not put back: the
        next Do makes it again. An interrupt inside a put-back stops the put-backs: that
        entry is ``lost`` unless it reads as at launch, every one after it is ``lost``, and
        the interrupt is kept in ``stopped``. An entry settled again — at the end of a Do
        whose put-back before a retry stranded the builder's version — keeps that aside's
        name while it is not back; once it is, the aside is deleted, as a put-back that went
        in deletes its own. Never raises an ``Exception``."""
        for name in changed:
            nodes = None if _is_snapshot(name) else self.held.get(name)
            stranded: list[Path] = []
            back = False
            if nodes is not None and self.stopped is None:
                try:
                    back = (_put_back_entry(d / name, nodes, stranded)
                            and _fingerprint(d / name) == before.get(name))
                except BaseException as exc:  # noqa: BLE001 — an interrupt: named, re-raised
                    self.stopped = exc
                    back = _fingerprint(d / name) == before.get(name)
            for seen in (self.restored, self.lost):
                if name in seen:
                    seen.remove(name)
            (self.restored if back else self.lost).append(name)
            if back:  # what an earlier put-back stranded is only the builder's version now
                aside = self.stranded.pop(name, None)
                if aside is not None:
                    _delete_aside(d / aside)
            elif stranded:
                self.stranded[name] = stranded[0].name
            # Else nothing was stranded this time (with the entry missing, nothing is moved
            # aside): an earlier put-back's aside, if any, still holds the builder's version
            # and stays named.

    def raise_stopped(self) -> None:
        """Raise the interrupt that landed inside a put-back, if one did (#920)."""
        if self.stopped is not None:
            raise self.stopped

    def before_retry(self, d: Path, before: dict[str, tuple], owned: list[str]) -> bool:
        """Before a retry is spawned: put back what the attempts so far changed and take out
        what they planted, so every entry another beat owns reads as it did at launch —
        there or not there. False — the retry must not be spawned, and the end of Do (run
        next) names what is left — when anything could not be put back or taken out, a
        Check or sign-off file is there (it stays, as the hold of every later Do), the
        bundle cannot be listed, or an interrupt landed inside a put-back (``stopped``: a
        Ctrl-C stops the Do even when the entry it landed in went back in). The rubric
        snapshot waits for the end of Do: each retry is sent the rubric text read before
        attempt 1, so it never reads the snapshot. What an attempt wrote straight into the
        bundle under a Do-owned name is Do's own, and also left for the end of Do
        (:func:`_bring_in`)."""
        try:
            audit = _audit_bundle(d, before, owned)
        except Exception:  # noqa: BLE001 — what cannot be listed cannot be shown as at launch
            return False
        removed, stuck = _scrub_planted(d, [n for n in audit.planted if not _is_snapshot(n)])
        self.removed += [n for n in removed if n not in self.removed]
        self.settle(d, before, [n for n in audit.changed if not _is_snapshot(n)])
        return self.stopped is None and not (self.lost or stuck or audit.held)


def _put_back_entry(p: Path, nodes: list[_HeldNode], stranded: list[Path]) -> bool:
    """Put held entry ``p`` back: a file with :func:`_put_back_file`, a directory whole."""
    _rel, mode, data = nodes[0]
    if data is not None:
        return _put_back_file(p, data, mode, stranded)
    return _put_back_tree(p, nodes, stranded)


def _unreadable(before: dict[str, tuple], owned: list[str]) -> list[str]:
    """What the listing ``before`` (:func:`_bundle_listing`) could not read outside what of
    ``owned`` is left to Do (:func:`_left_to_do`): each path it marks "?" (`_fingerprint`), a
    file it could not open or read or a directory it could not list — named with "/" on
    every host, as `_fingerprint` keeps the path below an entry as ``os.sep`` gives it
    (#920)."""
    return [n + node[0].replace(os.sep, "/") for n in before if not _left_to_do(n, owned)
            for node in before[n] if node[1:] == ("?",)]


def _refuse_unreadable(d: Path, unreadable: list[str], who: str = "builder") -> None:
    """Refuse Do, before the builder starts, when ``unreadable`` names anything audited in
    bundle ``d`` that the driver cannot read (#920). ``who`` is the leaf about to run in
    the bundle: the builder, or a sizer pass, before which neither starts (#918) — and for
    which Do's own paths count too, which are taken out rather than put back."""
    if unreadable:
        undone, started = (("put back", "the builder was not started") if who == "builder" else
                           ("undone", f"neither the {who} nor the builder was started"))
        raise _refuse(d, f"cannot read {json.dumps(sorted(set(unreadable)))} in the bundle, so "
                         f"a change the {who} made to it could be neither seen nor {undone}; "
                         f"{started}. Make it readable, then re-run.")


def _take_hold(d: Path, before: dict[str, tuple], owned: list[str], *,
               who: str = "builder") -> _Hold:
    """Hold, in driver memory, the bytes of each audited entry of bundle ``d`` there at
    launch, so Do can put back what its builder changes (#920). Taken right after the
    pre-launch listing ``before``, against which a put-back is judged.

    An entry is held whole or not at all, and what is held is capped, counted in one fixed
    order and never in listing order, so a bundle holds the same entries on every host:
    ``brief.md``, the other regular files sorted by name, then each real directory sorted by
    name, its files in sorted path order. A file over :data:`_HOLD_FILE_MAX` bytes is held
    by its fingerprint only (named when it changed, never put back) and counts for nothing;
    the first one that would take the running total past :data:`_HOLD_TOTAL_MAX`, and every
    entry after it, is held by its fingerprint only too. A directory with one such file in
    it, or with anything in it that is no regular file or real directory (a link, a FIFO),
    is held by its fingerprint only as a whole — never in part: a partial tree would leave
    out what the builder's version had there. So is a top-level link or FIFO, and so is the
    rubric snapshot, which the next Do makes again.

    Raises :class:`DoRefused`, before the builder starts, when an audited regular file
    cannot be read or an audited directory listed: the builder could change it unseen.
    ``who`` is the leaf the hold is taken for, which that line names (#918)."""
    names = [n for n in before if not _left_to_do(n, owned) and not _is_snapshot(n)]
    unreadable = _unreadable(before, owned)
    files = sorted((n for n in names if stat.S_ISREG(_lmode(d / n))),
                   key=lambda n: (n != "brief.md", n))
    dirs = sorted(n for n in names if stat.S_ISDIR(_lmode(d / n)))
    held: dict[str, list[_HeldNode]] = {}
    total, full = 0, False
    for name in [*files, *dirs]:
        nodes, whole = _entry_nodes(d / name)
        whole = whole and not full  # an entry after the one that crossed the cap
        for _rel, _mode, size in sorted((node for node in nodes if node[2] is not None),
                                        key=lambda node: node[0]):
            if size > _HOLD_FILE_MAX:  # by its fingerprint only; it never counts
                whole = False
                continue
            full = full or total + size > _HOLD_TOTAL_MAX
            if full:
                whole = False
            else:
                total += size
        if not whole:
            continue
        try:
            held[name] = [(rel, mode, None if size is None else _read_held(d / name / rel))
                          for rel, mode, size in nodes]
        except OSError:
            unreadable.append(name)
    _refuse_unreadable(d, unreadable, who)
    return _Hold(held)


def _put_back_said(hold: _Hold, who: str = "builder") -> list[str]:
    """The clauses naming each entry there at launch that the builder — or ``who``, the leaf
    that ran in the bundle (the sizer, #918) — changed or removed: put back as it was
    (``hold.restored``), or not (``hold.lost``, #920) — bar a rubric snapshot that went,
    which the next Do makes again — and, for one whose put-back moved that leaf's version
    aside and could not move it back, where that version is now. Names go through
    ``json.dumps``."""
    said = []
    if hold.restored:
        said.append(f"{json.dumps(hold.restored)}, there when the {who} started, changed or "
                    "went while it ran and was put back as it was then")
    snapshot = [n for n in hold.lost if _is_snapshot(n)]
    lost = [n for n in hold.lost if not _is_snapshot(n)]
    if lost:
        said.append(f"{json.dumps(lost)}, there when the {who} started, changed or went "
                    "while it ran and could NOT be put back: put those right by hand now — the "
                    "next Do, which a `pdca flow` run can start by itself in its next round, "
                    "builds on them as they are and does not flag them again")
    for name, aside in hold.stranded.items():
        said.append(f"to put {json.dumps(name)} back, the {who}'s version of it was moved to "
                    f"{json.dumps(aside)} in the bundle and could not be moved back: it is "
                    f"there now, so move it back to {json.dumps(name)} by hand")
    if snapshot:
        said.append(f"{json.dumps(snapshot)} went while it ran; the next Do makes it again")
    return said


def _planted_line(d: Path, how: str, held: list[str], removed: list[str], stuck: list[str],
                  hold: _Hold, stale: list[str] = (),
                  unlisted: Exception | None = None) -> str:
    """The ONE line naming what the builder left in the bundle that it must not have (#976),
    and each entry there at launch that it changed: put back (``hold.restored``) or not
    (``hold.lost``, #920). ``unlisted``: why the bundle could not be listed, when it could
    not — what was there at launch was then read by its name (:func:`_audit_known`), but
    nothing shows what else is there. Every name goes through ``json.dumps``, so a newline or
    terminal escape in one cannot split the line; the state is read, not assumed, and the
    next step given is the true one."""
    said = []
    if unlisted is not None:
        said.append(f"the bundle could not be listed ({json.dumps(repr(unlisted))}), so it "
                    "cannot be shown to hold no Check/sign-off file or other file the "
                    "builder added")
    if held:
        said.append(f"the bundle holds files only Check or sign-off may write: "
                    f"{json.dumps(held)}")
    if removed:
        said.append(f"{json.dumps(removed)}, written straight into the bundle, was taken "
                    "out again")
    if stuck:
        said.append(f"{json.dumps(stuck)}, written straight into the bundle, could NOT be "
                    "taken out")
    said += _put_back_said(hold)
    if stale:
        said.append(f"{json.dumps(stale)}, in the bundle from before this Do, has no copy in "
                    "the builder's output directory, so it is not this Do's")
    try:
        now = state.state(d)
    except Exception:  # noqa: BLE001 — this line must still be printed
        now = "unreadable"
    if now != state.PLANNED:  # only what the builder did can do that (an unwritable bundle)
        nxt = ("do NOT trust that state, which only what the builder did gives it: put right "
               "by hand every file this line names before anything else runs on it.")
    elif held:
        nxt = (f"a re-run is refused until {json.dumps(held)} are moved out of "
               f"{json.dumps(str(d))}.")
    elif stuck or stale:
        nxt = f"move {json.dumps([*stuck, *stale])} out of {json.dumps(str(d))} before a re-run."
    elif unlisted is not None:
        nxt = (f"before a re-run, make {json.dumps(str(d))} listable again and look in it by "
               "hand for anything the builder added.")
    elif any(not _is_snapshot(n) for n in hold.lost):
        nxt = "a re-run is not refused for them."
    elif hold.restored or hold.lost:
        nxt = "a plain re-run builds on the bundle as it was before this Do."
    else:
        nxt = f"a builder writes its outputs only to ${DO_OUTPUT_ENV}."
    return (f"after the builder {how}, {'; '.join(said)}. Nothing was copied in and the "
            f"bundle reads {now}; {nxt}")


def _dest_refusal(d: Path, name: str) -> str | None:
    """Why copy-in must not write ``name`` into bundle ``d``, or ``None`` (#976). Each part
    already there must be a real directory, the last a regular file, never a link — a
    ``t -> .`` link would turn a test file ``t/SUMMARY.md`` into the bundle's own
    ``SUMMARY.md``. As written and as resolved, the path must be one Do may own."""
    if not _mine(name):
        return f"{json.dumps(name)} is a path another beat owns"
    parts = Path(name).parts
    cur = d
    for i, part in enumerate(parts):
        cur = cur / part
        shown = json.dumps(Path(*parts[:i + 1]).as_posix())
        if os.path.islink(cur):
            return f"{shown} in the bundle is a symbolic link"
        if not os.path.lexists(cur):
            break
        if i == len(parts) - 1 and not stat.S_ISREG(os.lstat(cur).st_mode):
            return f"{shown} in the bundle is not a regular file"
        if i < len(parts) - 1 and not stat.S_ISDIR(os.lstat(cur).st_mode):
            return f"{shown} in the bundle is not a directory"
    real_bundle = Path(os.path.realpath(d))
    real = Path(os.path.realpath(d / name))
    if real == real_bundle or not real.is_relative_to(real_bundle):
        return f"{json.dumps(name)} resolves outside the bundle"
    if not _mine(real.relative_to(real_bundle).as_posix()):
        return f"{json.dumps(name)} resolves to a path another beat owns"
    return None


def _make_parents(d: Path, parent: Path, made: list[Path]) -> None:
    """Create the missing directories from bundle ``d`` down to ``parent`` one by one, each
    added to ``made`` (outermost first) as soon as it exists, so an undo can remove it."""
    cur = d
    for part in parent.relative_to(d).parts:
        cur = cur / part
        if not os.path.lexists(cur):
            cur.mkdir()
            made.append(cur)


#: One file copy-in renamed into the bundle: its name, where it went, and where the file
#: it replaced was moved aside (``None`` when there was none) — what undoing it needs.
_CopiedIn = tuple[str, Path, "Path | None"]


def _undo_copy_in(undo: list[_CopiedIn], copied: list[str], made: list[Path]) -> list[str]:
    """Put back what copy-in replaced and remove what it added — FILES first, ``patch.diff``
    first among them so the bundle reads PLANNED again at once, then the directories it
    made, innermost first. Returns the names it could not undo."""
    failed: list[str] = []
    for name, dest, backup in sorted(undo, key=lambda entry: entry[0] != "patch.diff"):
        try:
            if backup is not None:
                os.replace(backup, dest)
            else:
                dest.unlink(missing_ok=True)
        except OSError:
            failed.append(name)
            continue
        if name in copied:
            copied.remove(name)
    for p in reversed(made):
        with contextlib.suppress(OSError):
            p.rmdir()
    return failed


def _new_copy(src: Path, where: Path) -> Path:
    """A copy of ``src`` under a fresh ``.pdca-copy-in-…`` name in directory ``where``, with
    the mode a new file there gets — ``0o666``, or ``0o777`` when ``src`` is executable,
    less the umask — not ``mkstemp``'s ``0o600``. Neither end follows a symbolic link."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    mode = 0o777 if os.lstat(src).st_mode & stat.S_IXUSR else 0o666
    for _ in range(100):
        tmp = where / f"{_COPY_IN_PREFIX}{os.urandom(6).hex()}"
        try:
            out_fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, mode)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f"no free {_COPY_IN_PREFIX}* name in {where}")
    try:
        with os.fdopen(out_fd, "wb") as out, \
                os.fdopen(os.open(src, os.O_RDONLY | nofollow), "rb") as inp:
            shutil.copyfileobj(inp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _copy_in(d: Path, staging: Path, owned: list[str],
             copied: list[str]) -> tuple[list[_CopiedIn], list[Path]]:
    """Copy the names of ``owned`` from the output directory ``staging`` (its real path, read
    before launch) into bundle ``d``, in that order, ``patch.diff`` LAST. Fail-closed: each
    source must be a regular file whose real path is its own place under ``staging`` (no
    link on the way, ``staging`` itself included) and each destination pass
    :func:`_dest_refusal`, or nothing is copied. Each file goes to a temporary name, then is
    renamed into place; a file it replaces is moved aside. A failure part-way undoes it all
    — temporary files, files, then directories — and re-raises. ``copied`` collects the
    names renamed in."""
    plan: list[tuple[str, Path, Path]] = []
    for name in owned:
        src, dest = staging / name, d / name
        if not os.path.lexists(src):
            continue  # a bundle copy of a Do-owned name with none staged refused before
        if not stat.S_ISREG(os.lstat(src).st_mode) or os.path.realpath(src) != str(src):
            raise _refuse(d, f"the builder's {json.dumps(name)} is not a regular file inside "
                             f"its output directory {json.dumps(str(staging))}; nothing was "
                             f"copied in and the bundle stays {state.PLANNED}.")
        why = _dest_refusal(d, name)
        if why:
            raise _refuse(d, f"{why}, so the builder's {json.dumps(name)} cannot be copied "
                             f"there; nothing was copied in and the bundle stays "
                             f"{state.PLANNED}.")
        plan.append((name, src, dest))
    temps: list[Path] = []
    undo: list[_CopiedIn] = []
    made: list[Path] = []
    try:
        for _name, src, dest in plan:
            _make_parents(d, dest.parent, made)
            temps.append(_new_copy(src, dest.parent))
        for (name, _src, dest), tmp in zip(plan, temps):
            backup = None
            if os.path.lexists(dest):
                backup = dest.with_name(f"{_COPY_IN_PREFIX}{os.urandom(6).hex()}")
                os.replace(dest, backup)  # nothing is made under that name if this fails
            undo.append((name, dest, backup))
            os.replace(tmp, dest)
            copied.append(name)
    except BaseException:
        # The temporary copies go FIRST, then the files renamed in, then the directories:
        # a directory copy-in made can only be removed once it is empty.
        for tmp in temps:
            with contextlib.suppress(OSError):
                tmp.unlink()
        _undo_copy_in(undo, copied, made)
        raise
    return undo, made


def _copy_in_left_unsafe(d: Path, before: dict[str, tuple], owned: list[str],
                         copied: list[str]) -> str | None:
    """The bundle read back once copy-in is done: why it must be undone, or ``None`` (#976).
    Copy-in only adds Do's own files, ``patch.diff`` among them, so anything else
    :func:`_audit_bundle` finds, a copied file that resolves elsewhere, or a state other
    than BUILT came from outside it — as does a bundle that cannot be read back."""
    try:
        audit = _audit_bundle(d, before, owned, copied)
        now = state.state(d)
        real_bundle = Path(os.path.realpath(d))
        astray = [n for n in copied if Path(os.path.realpath(d / n)) != real_bundle / n]
    except Exception as exc:  # noqa: BLE001 — unreadable is unsafe
        return f"the bundle could not be read back after copy-in ({json.dumps(repr(exc))})"
    said = []
    if audit.held:
        said.append(f"the bundle held files only Check or sign-off may write: "
                    f"{json.dumps(audit.held)}")
    if audit.planted or audit.direct:
        said.append(f"{json.dumps([*audit.planted, *audit.direct])} had appeared in it")
    if audit.changed:
        said.append(f"{json.dumps(audit.changed)} had changed or gone")
    if astray:
        said.append(f"{json.dumps(astray)} no longer resolved into the bundle")
    if not said and now != state.BUILT:
        said.append(f"the bundle read {now}, not {state.BUILT}")
    return ("once copy-in was done, " + "; ".join(said)) if said else None


def _bring_in(d: Path, staging: Path, before: dict[str, tuple], owned: list[str],
              hold: _Hold, *, refuse_with: str = "", seed: _Seed | None = None) -> bool:
    """After a builder exited 0: take in its Do-owned outputs, or refuse (#976). True once
    they are in; False when it staged no ``patch.diff``: then nothing is copied in, as
    notes or a test alone would sit in a PLANNED bundle with no copy in the next Do's
    output directory, and that Do would refuse over them. ``refuse_with`` (#1029) is a
    reason found outside the bundle — a git redirect — to copy nothing in: what the builder
    planted in the bundle is still taken out first. ``seed`` is what the driver put into
    ``staging`` itself (#1054), which the line on a missing ``patch.diff`` does not count.

    What the builder planted or wrote straight into the bundle is taken back out, and what
    it changed that was there at launch is put back from ``hold`` (#920). Nothing is copied
    in, and Do raises with ONE line naming everything found, while a Check or sign-off file
    is there (it stays, and holds every later Do back), when anything else appeared or
    changed — in this attempt or an earlier one of the same Do (``hold`` carries those) —
    when a plant could not be taken out or was no regular file at ``patch.diff`` / the
    close marker, or when a Do-owned file in the bundle (written straight into it, or there
    from before) has no copy in the output directory to replace it. Otherwise copy-in, then
    the read-back, which takes the copy-in out again. A bundle that cannot be listed fails
    closed: what was there at launch is still read by its name and put back, and Do
    refuses, naming it (#920)."""
    audit, unlisted = _audit_or_known(d, before, owned)
    odd = _odd_past_plan(d, [*audit.planted, *audit.direct])
    removed, stuck = _scrub_planted(d, [*audit.planted, *audit.direct])
    hold.settle(d, before, audit.changed)
    # What a copy from the output directory replaces: a Do-owned name, or the close marker
    # (replaced by the staged patch.diff) — written by the attempt that exited 0. With no
    # such copy staged it fails closed; with no patch.diff staged nothing is copied, so
    # nothing replaces it.
    no_patch = not os.path.lexists(staging / "patch.diff")
    replaced = [n for n in removed if n in audit.direct or n.casefold() in _PAST_PLAN]
    unstaged = [n for n in replaced if no_patch
                or not os.path.lexists(staging / (n if n in audit.direct else "patch.diff"))]
    stale = [n for n in owned if _mine(n) and n not in audit.direct
             and os.path.lexists(d / n) and not os.path.lexists(staging / n)]
    # What an earlier attempt planted was taken out before a retry (#920): no copy replaces
    # it — a close marker included — so it refuses this Do whatever the last attempt staged.
    removed += [n for n in hold.removed if n not in removed]
    if (unlisted is not None or audit.held or hold.removed or hold.restored or hold.lost
            or stuck or odd or unstaged or stale or any(n not in replaced for n in removed)):
        raise _refuse(d, _planted_line(d, "exited", audit.held, removed, stuck, hold, stale,
                                       unlisted)) from unlisted
    if refuse_with:
        raise _refuse(d, f"{refuse_with}. Nothing was copied in; the builder's output stays in "
                         f"{json.dumps(str(staging))}.")
    if no_patch:
        try:
            kept = "which is kept" if _builder_left(staging, seed) else (
                "which held nothing of the builder's and is removed")
        except OSError:
            kept = "which is kept"
        print(f"leaves: {d.name} — the builder exited 0 but left no patch.diff in its "
              f"output directory {staging}, {kept}; nothing was copied in and the "
              f"bundle stays {state.PLANNED}.", file=sys.stderr)
        return False
    copied: list[str] = []
    undo, made = _copy_in(d, staging, owned, copied)
    try:
        unsafe = _copy_in_left_unsafe(d, before, owned, copied)
    except BaseException:
        _undo_copy_in(undo, copied, made)  # stopped before the read-back said it is Do's
        raise
    if unsafe:
        left = _undo_copy_in(undo, copied, made)
        # …and whatever appeared beside it goes too, and what changed is put back (#920) —
        # read by name when the bundle cannot be listed.
        again = _audit_or_known(d, before, owned)[0]
        left += _scrub_planted(d, [*again.planted, *again.direct])[1]
        hold.settle(d, before, again.changed)
        undone = ("what copy-in had added, and anything that had appeared, was taken out "
                  "again" if not left else
                  f"{json.dumps(sorted(set(left)))} could NOT be taken out again; move those "
                  "out by hand")
        undone += "".join(f"; {s}" for s in _put_back_said(hold))
        raise _refuse(d, f"{unsafe}; {undone}. The builder's output stays in "
                         f"{json.dumps(str(staging))}. Move any Check or sign-off file out "
                         f"of {json.dumps(str(d))}, then re-run.")
    for _name, _dest, backup in undo:
        if backup is not None:
            with contextlib.suppress(OSError):
                backup.unlink()
    if replaced:
        print(f"leaves: {d.name} — the builder also wrote {json.dumps(replaced)} straight "
              "into the bundle; taken out again, and the copies from its output directory "
              "were brought in instead.", file=sys.stderr)
    return True


def _clean_after_builder(d: Path, before: dict[str, tuple], owned: list[str],
                         how: str, hold: _Hold) -> None:
    """After a builder that failed, raised or was stopped (#976): nothing is copied in,
    what it planted is taken out, what it changed is put back (#920), and all it left that
    it must not have is named on ONE line. Never raises an ``Exception``: the caller
    re-raises the builder's own failure."""
    try:
        line = _after_builder_line(d, before, owned, how, hold)
        if line:
            print(f"leaves: {d.name} — {line}", file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 — the report must not replace what it reports on
        pass


def _after_builder_line(d: Path, before: dict[str, tuple], owned: list[str], how: str,
                        hold: _Hold) -> str | None:
    """:func:`_clean_after_builder`'s clean-up; returns its one line, or ``None`` when the
    builder left nothing to name — in any attempt of this Do (``hold`` carries those). A
    bundle that cannot be listed is read by name (:func:`_audit_known`), so what was there
    at launch is still put back, and the line says the bundle could not be listed."""
    audit, unlisted = _audit_or_known(d, before, owned)
    removed, stuck = _scrub_planted(d, [*audit.planted, *audit.direct])
    removed += [n for n in hold.removed if n not in removed]  # taken out before a retry
    hold.settle(d, before, audit.changed)
    if unlisted is not None or audit.held or removed or stuck or hold.restored or hold.lost:
        return _planted_line(d, how, audit.held, removed, stuck, hold, unlisted=unlisted)
    return None


def _report_failed_do(d: Path, staging: Path | None = None, owned=(), *,
                      refused: bool = False) -> None:
    """What a failed Do left, and what a plain re-run would do next (#537). Since #976 a
    failed Do copies nothing in: the builder's work stays in its output directory, kept
    when it holds anything, and named with the names read before launch (``owned``).

    Printed for EVERY failed Do — transient, substantive or setup — because the honest
    next action depends on the residue, not on why the builder died. The state is ASKED
    (:func:`state.state`), never inferred from which files are present: a bundle left
    holding patch.diff reads BUILT (state.py:347-364), and ``driver.advance`` then runs
    Check on it, not Do (driver.py:76). Reporting only — nothing here deletes anything.
    """
    issue = d.name.removeprefix("issue_")
    # A refusal's line says what is in the bundle (a copy-in it could not take out again,
    # too), so the report defers to it rather than say "nothing" over it.
    said = ("the 'Do refused' line above says what is in the bundle" if refused
            else "nothing was copied into the bundle")
    if staging is not None and staging.is_dir():
        left = ", ".join(n for n in owned if (staging / n).is_file()) or "none of its outputs"
        print(f"leaves: {d.name} — {said}; the builder's output directory is kept at "
              f"{staging} ({left}), and nothing deletes it.", file=sys.stderr)
    else:
        print(f"leaves: {d.name} — {said}, and no patch.diff, build-notes.md or brief-named "
              "test file was left in an output directory.", file=sys.stderr)
    now = state.state(d)
    try:
        held = state.later_beat_evidence(d)
    except OSError:
        held = []
    if now == state.HELD:   # read off no file: the `pdca flow` run driving it stopped it
        advice = ("the `pdca flow` run driving it reads it no further (#1127); its `flow:` "
                  "line says why, and what to check by hand before a plain re-run (`pdca "
                  f"run {issue}`).")
    elif now == state.BUILT:
        advice = (f"the bundle now reads {now}, so a plain re-run (`pdca run {issue}`) runs "
                  "CHECK on that unfinished patch.diff, not Do. To rebuild instead, move "
                  "patch.diff out of the bundle first.")
    elif now == state.PLANNED and held:
        advice = (f"the bundle still reads {now}, but a plain re-run (`pdca run {issue}`) is "
                  "refused until the Check/sign-off files named above are moved out of it.")
    elif now == state.PLANNED and refused:
        advice = (f"the bundle still reads {now}; read the 'Do refused' line above before a "
                  f"plain re-run (`pdca run {issue}`), which builds again in a fresh output "
                  "directory.")
    elif now == state.PLANNED:
        advice = (f"the bundle still reads {now}, so a plain re-run (`pdca run {issue}`) "
                  "starts Do again.")
    else:  # Do ran at PLANNED and copied nothing in: only what the builder did explains it
        advice = (f"the bundle reads {now} only because of what the builder did; do NOT "
                  "trust that state — put right by hand the files named above.")
    print(f"leaves: {d.name} — next: {advice}", file=sys.stderr)


# ----------------------------------------------------------------------------
# The tree the builder edits, and the git files that say where its repository is (#1029, of
# #977). The builder edits the lane worktree or, with no worktree by design, the brief's
# target checkout outside the instance — never the instance root, and never the operator's
# checkout when a worktree was expected and could not be made. A lane's git metadata lives
# under the PRIMARY checkout's `.git` (`worktree._wt_dir`, `worktree.ensure`), outside every
# sandbox, and the driver runs git there next: what tells git where a repository is gets
# checked before Do, recorded before launch, and checked and put back once the builder stops.
# ----------------------------------------------------------------------------
#: Families with a sandbox mechanism the harness configures or reads. Every other one —
#: ``generic``, ``other``, an unknown name — runs with none, and each Do says so once.
_SANDBOX_FAMILIES = frozenset({"claude", "codex", "gemini"})
#: The files of a linked worktree's git dir (``<common>/worktrees/<name>/``) that say where
#: the repository is (``commondir``), where the worktree is (``gitdir``, which ``git worktree
#: prune`` reads) or what git applies there (``config.worktree``).
_GIT_LINK_FILES = ("commondir", "gitdir", "config.worktree")
#: What ``git worktree add`` writes into a new git dir's ``commondir``.
_COMMONDIR = b"../..\n"
#: How much of a git link file is read: git writes a few bytes there, so a larger one is
#: not git's, and is never read whole (a sparse 1 TB ``gitdir`` must not exhaust memory).
_LINK_READ_MAX = 4096
#: How much of a ``config.worktree`` is read, for the same reason: a settings file is larger
#: than a link file, so its cap is too.
_CONFIG_READ_MAX = 1 << 16
#: Why a symbolic link on what git follows to a repository stops Do.
_GIT_LINKED = ("symbolic link(s) on a path git follows to find a repository and its "
               "settings: git never makes one there nor writes a path through one, the driver "
               "checks those paths without following a link, and links there are not "
               "supported. A link you made yourself (a worktree added through a linked "
               "directory): re-create that worktree from its real path with `git worktree "
               "add`; a link the builder made: remove it")
#: Why the check once a builder stops goes no further than a directory that no longer stands
#: as it did when the builder launched (#1089).
_GIT_MOVED = ("each no longer the directory that stood there when the builder launched "
              "(another directory or a symbolic link stands there now, or nothing does, or it "
              "cannot be read), so nothing was put back, removed or run through it, and what "
              "lies beyond it was left as it is. Look at what stands there (a link: where "
              "it leads, and what is there), take it out — a link itself, never what it leads "
              "to — and put back what stood there at launch; for the lane worktree, `git "
              "worktree prune` from the main checkout once nothing stands at its path does "
              "too, and the next Do makes the lane again")
#: A git config section header, alone on its line but for a comment: ``[name]`` or
#: ``[name "subsection"]``. Git also takes a setting after the header on the same line; such
#: a line matches nothing here, so a file holding one is never read past
#: (:func:`_config_lines`).
_CONFIG_HEADER = re.compile(
    rb'\[(?P<name>[A-Za-z0-9.-]+)(?P<sub>[ \t]+"(?:[^"\\]|\\.)*")?\][ \t]*(?:[;#].*)?')
#: A git config setting line: a key, then ``= value`` or nothing (a boolean true).
_CONFIG_KEY = re.compile(rb"(?P<key>[A-Za-z][A-Za-z0-9-]*)[ \t]*(?:=(?P<value>.*))?")
#: The settings ``git sparse-checkout`` writes into a ``config.worktree``.
_SPARSE_KEYS = frozenset({(b"core", b"sparsecheckout"), (b"core", b"sparsecheckoutcone"),
                          (b"index", b"sparse")})
#: A value git reads as boolean true.
_CONFIG_TRUE = re.compile(rb"[ \t]*(?:true|yes|on|1)[ \t]*(?:[;#].*)?", re.IGNORECASE)
#: A config value git reads exactly as written, but for the blanks around it: no quote,
#: backslash or comment character in it. Any other value is never taken apart here.
_CONFIG_PLAIN = re.compile(rb'[ \t]*(?P<value>[^ \t"\\;#](?:[^"\\;#]*[^ \t"\\;#])?)[ \t]*')


def _plain(p: Path) -> list[Path]:
    """``p`` absolute with no ``.`` or ``..`` left in it, in both its spellings: as written
    with them taken out, and as the kernel reads it (its real path). They differ when a link
    comes before a ``..``, and both are kept. ``Path.is_relative_to`` is lexical, so a path
    is never compared with its ``..`` still in it (``root/../bundles`` is not in ``root``)."""
    return [Path(s) for s in dict.fromkeys((os.path.abspath(p), os.path.realpath(p)))]


def _inside(p: Path, parent: Path) -> bool:
    """True if ``p`` is ``parent`` or lies under it, in either spelling of either path."""
    return any(a == b or a.is_relative_to(b) for a in _plain(p) for b in _plain(parent))


def _fenced(d: Path, cfg: Config) -> list[tuple[str, Path]]:
    """What the tree a builder edits may not hold, each with its name for a refusal line: the
    instance root, the bundle root wherever it is configured, this bundle, and the Do output
    base, which holds every Do's output directory (another lane's copy-in reads it)."""
    return [("instance root", Path(cfg.root)), ("bundle root", Path(cfg.bundle_root)),
            ("bundle", d), ("Do output directories", _output_base(cfg))]


def _lane_expected(d: Path, cfg: Config) -> bool:
    """Whether Do is to run in a lane worktree: isolation is on and the target is a
    worktree-capable git checkout (``worktree._target``, which runs no git)."""
    return bool(cfg.worktree) and worktree._target(d, cfg) is not None


def _in_place_target(d: Path, cfg: Config, target: Path) -> Path:
    """``target`` as the tree a builder edits in place, with no worktree by design — or
    :class:`DoRefused`: it must be an existing directory, git checkout or not, that neither
    lies inside nor holds what :func:`_fenced` names."""
    if not target.is_dir():
        raise _refuse(d, f"the brief's target checkout {json.dumps(str(target))} is no "
                         "directory here, so the builder has no tree to edit outside the "
                         "instance; it was not started. Clone the target there (or map it in "
                         "[publisher.checkouts]), or fix the brief's `Repo + branch target`, "
                         "then re-run.")
    for label, protected in _fenced(d, cfg):
        if _inside(target, protected) or _inside(protected, target):
            where = "lies inside" if _inside(target, protected) else "holds"
            raise _refuse(d, f"the brief's target checkout {json.dumps(str(target))} {where} "
                             f"the {label} {json.dumps(str(protected))}, and with no worktree "
                             "the builder edits that checkout in place; it was not started. "
                             "Clone the target outside the instance (or map it in "
                             "[publisher.checkouts]), then re-run.")
    return target


def _target_checkout(d: Path, cfg: Config) -> Path:
    """The brief's target checkout (``publish._checkout_path``), read before Do writes
    anything or ``worktree.ensure`` runs any git — or :class:`DoRefused`. A brief with no
    ``Repo + branch target`` names no tree outside the instance to edit; a checkout that holds
    the instance (an instance inside the repository it works on) would hand a builder the
    instance with it, and the driver's git on that checkout (publish's stash, an
    ``update-ref``) rewrites the instance's files. With no lane to come, the checkout is the
    tree the builder edits, so it is held to :func:`_in_place_target` here already."""
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    try:
        repo_spec, _base, _slug = publish._resolve_target(d)
    except Exception as exc:  # noqa: BLE001 — an unreadable target is no target
        raise _refuse(d, f"the brief's `Repo + branch target` could not be read "
                         f"({json.dumps(str(exc))}); the builder was not started. Fix it, then "
                         "re-run.") from exc
    if not repo_spec:
        raise _refuse(d, "the brief names no `Repo + branch target`, so the builder has no "
                         "tree to edit outside the instance, and it never edits the instance "
                         "root; it was not started. Add a `Repo + branch target` to the brief, "
                         "then re-run.")
    target = publish._checkout_path(cfg, repo_spec)
    for label, protected in _fenced(d, cfg):
        if _inside(protected, target):
            raise _refuse(d, f"the {label} {json.dumps(str(protected))} lies inside the target "
                             f"checkout {json.dumps(str(target))}, which the builder would "
                             "edit and the driver runs git on; it was not started. Move the "
                             "instance (and its .pdca-do directory beside it) out of the target "
                             "checkout, then re-run.")
    if not _lane_expected(d, cfg):
        _in_place_target(d, cfg, target)
    return target


def _builder_edit_root(d: Path, cfg: Config, wt: Path | None, target: Path) -> Path:
    """The tree the builder edits: the lane worktree ``wt``, or with no worktree by design the
    brief's ``target`` checkout — or :class:`DoRefused` before launch.

    By design means ``cfg.worktree`` is off, or the target is no worktree-capable git checkout
    (``worktree._target`` is None): then the target is held to :func:`_in_place_target`, as
    :func:`_target_checkout` held it before Do wrote anything. A worktree-capable target with
    isolation on and no worktree means isolation FAILED (``worktree.ensure`` could not reset,
    clean or add the lane, or raised): Do never falls back to the operator's checkout (#235),
    whatever the family."""
    if wt is not None:
        for label, protected in _fenced(d, cfg):
            if _inside(protected, wt):
                raise _refuse(d, f"the {label} {json.dumps(str(protected))} lies inside the "
                                 f"worktree {json.dumps(str(wt))} the builder would edit; it "
                                 "was not started. Move the instance out of it, then re-run.")
        return Path(wt)
    if _lane_expected(d, cfg):
        raise _refuse(d, f"worktree isolation is on and {json.dumps(str(target))} is a git "
                         "checkout, but `worktree.ensure` made no worktree for this Do (the "
                         "worktree failure is on the `worktree:` line above), and Do never "
                         "falls back to editing the operator's checkout; the builder was not "
                         "started. Fix the worktree failure, then re-run.")
    return _in_place_target(d, cfg, target)


def _unconfined_why(profile: families.FamilyProfile) -> str:
    """Why no sandbox bounds this builder, or ``""``: a family with no sandbox mechanism the
    harness configures or reads (not one of :data:`_SANDBOX_FAMILIES`)."""
    if profile.name in _SANDBOX_FAMILIES:
        return ""
    return (f"the '{profile.name}' family has no sandbox the harness configures or can see "
            "in its argv")


def _link_state(p: Path, cap: int = _LINK_READ_MAX) -> bytes | str | None:
    """What ``p`` reads as: its bytes, ``None`` when absent, or ``"?"`` when it is no regular
    file (git follows a link; nothing git writes there is one), is larger than ``cap``, or
    cannot be read — read no further than ``cap`` (:data:`_LINK_READ_MAX`;
    :data:`_CONFIG_READ_MAX` for a ``config.worktree``), never through a link, and never
    waiting on a FIFO. The one reader the lane's own checks use too
    (``worktree._small_file``, #1052). Never raises."""
    return worktree._small_file(p, cap)


def _read_max(name: str) -> int:
    """The read cap of the git file ``name`` (:func:`_link_state`)."""
    return _CONFIG_READ_MAX if name == "config.worktree" else _LINK_READ_MAX


def _lstat_id(p: Path, *, ctime: bool = False, strict: bool = False) -> tuple | None:
    """Which file ``p`` is and how it stood (device, inode, type, size, mtime), read without
    following a link; ``None`` when it cannot be read. What a ``"?"`` from :func:`_link_state`
    is compared by: its content is never read. ``ctime``: its status-change time too (#1038),
    which no unprivileged process can set back, so a rewrite that restores the size and the
    mtime is still seen. ``strict``: the ``OSError`` is raised instead of ``None``, for a
    caller that must tell a file that is not there from one it cannot read (#1038)."""
    try:
        st = os.lstat(p)
    except OSError:
        if strict:
            raise
        return None
    found = (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns)
    return (*found, st.st_ctime_ns) if ctime else found


def _steps(p: Path) -> list[Path]:
    """Each step of the way to ``p`` as it is spelled, from the top down: every directory above
    it and ``p`` itself."""
    return [*reversed(p.parents), p]


def _dir_id(p: Path) -> tuple | None:
    """What stands at ``p`` as the kernel finds it on its way through (#1089): its device,
    inode and type, read by ``lstat`` — the steps above it followed, ``p`` itself not — and,
    for a symbolic link, what it holds and the file it leads to. Not :func:`_lstat_id`: a
    directory's size and mtime change whenever a file is made in it. None when nothing can be
    read there. Never raises."""
    try:
        st = os.lstat(p)
        if not stat.S_ISLNK(st.st_mode):
            return (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode))
        to = os.stat(p)
        return (st.st_dev, st.st_ino, stat.S_IFLNK, os.readlink(p),
                to.st_dev, to.st_ino, stat.S_IFMT(to.st_mode))
    except Exception:  # noqa: BLE001 — never raises: what cannot be read is never the same
        return None


def _plantable(p: Path) -> bool:
    """Whether a builder could have made the link ``p``: the directory it is in is this
    user's, or writable by it. A link in a directory that is neither (macOS's ``/var`` and
    ``/tmp`` in a root-owned ``/``) was made by whoever owns that directory, never by a
    builder running as this user, so it is followed, not reported. Where that cannot be told
    — the directory cannot be read, or the host has no POSIX owner to compare with (Windows
    has no ``os.geteuid``) — every link counts as one a builder could have made, so it is
    reported, never followed. Never raises."""
    geteuid = getattr(os, "geteuid", None)
    try:
        st = os.lstat(p.parent)
        return geteuid is None or st.st_uid == geteuid() or os.access(p.parent, os.W_OK)
    except Exception:  # noqa: BLE001 — unknowable: reported, never followed
        return True


def _is_link(p: Path, links: list[Path]) -> bool:
    """True when ``p`` is a symbolic link a builder could have made (added to ``links``)."""
    if os.path.islink(p) and _plantable(p):
        links.append(p)
        return True
    return False


def _walk(base: Path, text: bytes | str | None, links: list[Path]) -> Path | None:
    """Where the path in a git link file's ``text`` leads, read as git reads it (trailing
    CR/LF dropped, relative to ``base``) and worked out one component at a time WITHOUT
    following a link a builder could have made (:func:`_plantable`). None when ``text`` is
    no path, or when such a component is a link: that one is added to ``links``."""
    if not isinstance(text, bytes):
        return None
    try:
        parts = Path(os.fsdecode(text.rstrip(b"\r\n"))).parts
    except Exception:  # noqa: BLE001 — not a path
        return None
    if not parts:
        return None
    here = base
    for part in parts:
        here = here.parent if part == ".." else here / part
        if _is_link(here, links):
            return None
    return here


def _worktree_entries(common: Path) -> list[os.DirEntry]:
    """The entries of ``<common>/worktrees``, by name; none when it is absent or a link.
    Raises ``OSError`` when it is there but cannot be listed: every check decides on this
    listing, so what it cannot see is never read as "nothing there"."""
    wts = common / "worktrees"
    if os.path.islink(wts):
        return []
    try:
        with os.scandir(wts) as entries:
            return sorted(entries, key=lambda e: e.name)
    except FileNotFoundError:
        return []


def _git_symlinks(common: Path, entries: list[os.DirEntry]) -> list[Path]:
    """The links a builder could have made on what git follows from ``common`` to a
    repository and its settings, found without following one: the common dir's ``commondir``,
    ``worktrees/`` and each of its ``entries``, an entry's :data:`_GIT_LINK_FILES`, and the
    paths its ``commondir`` and ``gitdir`` name and the ``.git`` file there names back. An
    error is raised, never taken for "no link there": a scan that stopped part-way would
    otherwise pass as a full one."""
    links: list[Path] = []
    for p in (common / "commondir", common / "worktrees"):
        _is_link(p, links)
    _walk(common, _link_state(common / "commondir"), links)
    for p in (Path(e.path) for e in entries):
        if _is_link(p, links) or not os.path.isdir(p):
            continue
        for name in _GIT_LINK_FILES:
            _is_link(p / name, links)
        _walk(p, _link_state(p / "commondir"), links)
        dotgit = _walk(p, _link_state(p / "gitdir"), links)
        body = _link_state(dotgit) if dotgit is not None else None
        if isinstance(body, bytes) and body.startswith(b"gitdir: "):
            _walk(dotgit.parent, body[8:], links)
    return list(dict.fromkeys(links))


def _static_common(primary: Path, links: list[Path]) -> Path | None:
    """The common git dir of checkout ``primary``, worked out from the files alone — no git
    is run, since git follows exactly what this is checking. ``.git`` a directory: that one;
    a ``gitdir:`` file: the git dir it names, or that dir's own ``commondir`` target. None
    when it cannot tell; a link a builder could have made on the way goes into ``links``."""
    dotgit = Path(primary) / ".git"
    if _is_link(dotgit, links):
        return None
    try:
        mode = os.lstat(dotgit).st_mode
    except OSError:
        return None
    if stat.S_ISDIR(mode):
        return dotgit
    body = _link_state(dotgit)
    if not (isinstance(body, bytes) and body.startswith(b"gitdir: ")):
        return None
    git_dir = _walk(dotgit.parent, body[8:], links)
    if git_dir is None:
        return None
    pointed = _link_state(git_dir / "commondir")
    return git_dir if pointed is None else _walk(git_dir, pointed, links)


def _same(a: Path | None, b: Path | None) -> bool:
    """Whether ``a`` and ``b`` both exist and are the same file or directory. Never raises."""
    if a is None or b is None:
        return False
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        return False


def _backlink(entry: Path, gitdir: bytes | str | None) -> str:
    """How the ``gitdir`` of linked worktree git dir ``entry`` stands, given what
    :func:`_link_state` read there — where ``git worktree list`` / ``prune`` / ``remove`` look
    for that worktree:

    * ``"back"`` — it names a ``.git`` file that names ``entry`` back: git's own state;
    * ``"gone"`` — it is missing, or names nothing that exists: the worktree is deleted
      (``git worktree remove`` deletes the tree before its git dir; ``git worktree prune``
      drops such a git dir), or ``git worktree add`` has written ``gitdir`` and not yet the
      tree's ``.git``;
    * ``"astray"`` — anything else: no small regular file, a link a builder could have made
      on the way (:func:`_walk`), or an existing file or directory that does not name
      ``entry`` back. Git never leaves one."""
    if gitdir is None:
        return "gone"
    dotgit = _walk(entry, gitdir, [])
    if dotgit is None:
        return "astray"
    if not os.path.lexists(dotgit):
        return "gone"
    body = _link_state(dotgit)
    back = (_walk(dotgit.parent, body[8:], [])
            if isinstance(body, bytes) and body.startswith(b"gitdir: ") else None)
    return "back" if _same(back, entry) else "astray"


def _lane_git(wt: Path, common: Path, links: list[Path]) -> tuple[bool, Path | None]:
    """The lane worktree ``wt``'s own git dir: ``(False, <dir>)`` when its ``.git`` file names
    a git dir in ``<common>/worktrees`` whose ``gitdir`` names that same ``.git`` back, each
    read without following a link a builder could have made (:func:`_walk`; one found goes
    into ``links``). ``(False, None)`` for a lane not made yet, or an empty one:
    ``worktree.ensure`` makes it. ``(True, None)`` — astray — when the ``.git`` would send git
    anywhere else, or when the lane holds files but no ``.git``, which ``worktree.ensure`` can
    neither reset nor make again."""
    dotgit = wt / ".git"
    if not os.path.lexists(dotgit):
        try:
            with os.scandir(wt) as entries:
                return next(entries, None) is not None, None
        except FileNotFoundError:
            return False, None
        except OSError:
            return True, None
    body = _link_state(dotgit)
    entry = (_walk(wt, body[8:], links)
             if isinstance(body, bytes) and body.startswith(b"gitdir: ") else None)
    back = _walk(entry, _link_state(entry / "gitdir"), links) if entry is not None else None
    if _same(entry.parent if entry is not None else None, common / "worktrees") \
            and _same(back, dotgit):
        return False, entry
    return True, None


def _config_lines(cw: bytes | str | None) -> list[tuple[bytes, bytes | None, bytes,
                                                         bytes | None]] | None:
    """The lines of git config file ``cw`` that set something, each stripped and read with
    the section it is in, as ``(section, key, line, value)``: ``key`` is None for a header
    line; ``section`` and ``key`` are lowercased, a subsection kept with its section
    (``remote "origin"``); ``value`` is None for a key with no ``=``. Comments and blank lines
    are left out; nothing is read for a file that is absent. None when ``cw`` is no bytes or
    holds a line this does not know — a header with more after it, a value continued on the
    next line, a setting before any header, anything that is no header, setting or comment
    — so nothing a file sets is ever read past."""
    if cw is None:
        return []
    if not isinstance(cw, bytes):
        return None
    out: list[tuple[bytes, bytes | None, bytes, bytes | None]] = []
    section = None
    for raw in cw.split(b"\n"):
        line = raw.removesuffix(b"\r").strip()
        if not line or line[:1] in (b"#", b";"):
            continue
        if line.endswith(b"\\"):
            return None
        if line[:1] == b"[":
            if (m := _CONFIG_HEADER.fullmatch(line)) is None:
                return None
            section = m["name"].lower() + (b" " + m["sub"].strip() if m["sub"] else b"")
            out.append((section, None, line, None))
        elif section is not None and (m := _CONFIG_KEY.fullmatch(line)) is not None:
            out.append((section, m["key"].lower(), line, m["value"]))
        else:
            return None
    return out


def _settings(cw: bytes | str | None, *, git_copy: bool = False) -> tuple[bytes, ...] | None:
    """What git config file ``cw`` sets beyond sparse checkout's own keys
    (:data:`_SPARSE_KEYS`): its header and setting lines in order, with those keys and every
    header left with no setting under it taken out, so two files that differ only there read
    the same. ``git_copy``: as ``git worktree add`` copies the ``config.worktree`` of the
    checkout it runs in into a new worktree's git dir — ``core.worktree``, and a ``core.bare``
    that is true, taken out. ``()`` for an absent file; None when :func:`_config_lines`
    cannot read it."""
    lines = _config_lines(cw)
    if lines is None:
        return None
    kept: list[tuple[bool, bytes]] = []
    for section, key, line, value in lines:
        if key is not None and ((section, key) in _SPARSE_KEYS or (
                git_copy and section == b"core"
                and (key == b"worktree"
                     or (key == b"bare" and (value is None or _CONFIG_TRUE.fullmatch(value)))))):
            continue
        kept.append((key is None, line))
    return tuple(line for i, (header, line) in enumerate(kept)
                 if not (header and (i + 1 == len(kept) or kept[i + 1][0])))


def _inert(now: bytes | str | None, was: bytes | str | None,
           copies: tuple[bytes, ...]) -> bool:
    """Whether a ``config.worktree`` that reads ``now`` where it read ``was`` at launch adds no
    setting git itself would not have put there (:func:`_settings`, sparse checkout's own keys
    free to change): none at all, the same ones as at launch, or — for a git dir ``git
    worktree add`` may have filled — those of one of ``copies`` as git copies it. ``copies``
    are the ``config.worktree`` files of the worktrees ``git worktree add`` may run in, as
    each read at launch, never as read after the builder ran: a builder could write the same
    setting into two files."""
    have = _settings(now)
    return have is not None and (have == () or have == _settings(was) or any(
        have == _settings(c, git_copy=True) for c in copies))


def _moves_work_tree(cw: bytes | str | None, git_dir: Path, tree: Path) -> bool:
    """Whether a ``config.worktree`` of git dir ``git_dir`` that reads ``cw``
    (:func:`_link_state`) can send git's work tree anywhere but ``tree``: it holds a
    ``core.worktree`` that does not lead to ``tree`` itself — read as git reads it, relative
    to ``git_dir``, without following a link a builder could have made (:func:`_walk`) — or one
    whose value is not plain (:data:`_CONFIG_PLAIN`), or it cannot be read as plain settings at
    all (:func:`_config_lines`). What cannot be read is never taken for "no work tree set"."""
    lines = _config_lines(cw)
    if lines is None:
        return True
    for section, key, _line, value in lines:
        if (section, key) == (b"core", b"worktree"):
            plain = _CONFIG_PLAIN.fullmatch(value) if value is not None else None
            if plain is None or not _same(_walk(git_dir, plain["value"], []), tree):
                return True
    return False


def _commondir_ok(entry: Path, commondir: bytes | str | None, common: Path, *,
                  missing_ok: bool) -> bool:
    """Whether git dir ``entry``'s ``commondir``, read as ``commondir``, leads git to
    ``common``: what ``git worktree add`` writes (:data:`_COMMONDIR`), or another spelling of
    that same directory (an absolute path) reached without a link a builder could have made
    (:func:`_walk`). A missing one passes when ``missing_ok``: another ``git worktree add`` or
    ``remove`` under way."""
    if commondir is None:
        return missing_ok
    return commondir == _COMMONDIR or _same(_walk(entry, commondir, []), common)


def _read_entries(common: Path, entries: list[os.DirEntry], lane: Path | None,
                  lane_wt: Path | None) -> tuple[
        dict[Path, bytes | str | None], dict[Path, tuple | None], list[Path]]:
    """Every git dir under ``<common>/worktrees`` (its listed ``entries``), read once by the
    same rule for the hold before Do and the record at launch: what each
    :data:`_GIT_LINK_FILES` file reads as (:func:`_link_state`; ``"?"`` for an entry that is no
    directory, where git reads no file), the :func:`_lstat_id` of each file read as ``"?"``,
    and the files that are not git's — a ``commondir`` that does not lead to ``common``
    (:func:`_commondir_ok`), or a ``gitdir`` that is astray (:func:`_backlink`). A missing
    ``commondir`` passes, except in ``lane``: the git dir of the lane worktree ``lane_wt``
    whose git the driver runs next, which with none git reads as a repository itself, its own
    config and hooks included, and whose ``config.worktree`` must send git's work tree
    nowhere but ``lane_wt`` (:func:`_moves_work_tree`). A ``gitdir`` naming nothing that
    exists passes too: git's own state for a deleted worktree, which ``git worktree prune``
    clears."""
    seen: dict[Path, bytes | str | None] = {}
    ids: dict[Path, tuple | None] = {}
    found: list[Path] = []
    for entry in entries:
        p = Path(entry.path)
        if not entry.is_dir(follow_symlinks=False):
            seen[p] = "?"  # a link there is reported by `_git_symlinks`
            continue
        for name in _GIT_LINK_FILES:
            seen[p / name] = now = _link_state(p / name, _read_max(name))
            if now == "?":
                ids[p / name] = _lstat_id(p / name)
        mine = _same(p, lane)
        if not _commondir_ok(p, seen[p / "commondir"], common, missing_ok=not mine):
            found.append(p / "commondir")
        if _backlink(p, seen[p / "gitdir"]) == "astray":
            found.append(p / "gitdir")
        if mine and lane_wt is not None \
                and _moves_work_tree(seen[p / "config.worktree"], p, Path(lane_wt)):
            found.append(p / "config.worktree")
    return seen, ids, found


def _unlistable(d: Path, common: Path, exc: OSError, when: str) -> DoRefused:
    return _refuse(d, f"{json.dumps(str(common / 'worktrees'))} cannot be listed "
                      f"({json.dumps(str(exc))}), so the files there that say where each "
                      "worktree's repository is could not be checked; the builder was not "
                      f"started{when}. Make it readable, then re-run.")


def _not_git_line(found: list[Path], when: str) -> str:
    return (f"{json.dumps([str(p) for p in dict.fromkeys(found)])} would point git at another "
            "repository's config and hooks or at another work tree, or is no file git wrote. "
            f"The builder was not started{when}. To fix each: a `commondir` under "
            "`worktrees/` — write `../..` into it, what `git worktree add` writes; a "
            "`commondir` in the repository's own git dir — delete it, git never writes one "
            "there; a `gitdir` — run `git worktree repair <that worktree>` from the main "
            "checkout, or `git worktree prune` if that worktree is gone; the main checkout's "
            "`config.worktree` (in the repository's own git dir) — take out a `core.worktree` "
            "that names another directory (`git config --file <it> --unset-all "
            "core.worktree`), and write plainly one that cannot be read as plain settings (a "
            "setting on a header's line, a value continued on the next line, over 64 KiB); the "
            "lane worktree's `.git` or `config.worktree` — remove the lane with `git worktree "
            "remove --force <lane>` (or, if git no longer knows it, delete it and run `git "
            "worktree prune`), and the next Do makes it again; a `.git` that cannot be read — "
            "make it readable. Then re-run.")


class _GitLinks(NamedTuple):
    """The git links recorded before a builder starts (:func:`_scan_git`)."""
    common: Path                              # the common dir
    seen: dict[Path, bytes | str | None]      # what each recorded path read as then
    #                                         # (:func:`_link_state`; ``"?"`` for a
    #                                         # ``worktrees/`` entry that was no directory)
    gitfile: Path | None = None               # the lane worktree's own ``.git`` file
    ids: dict[Path, tuple | None] | None = None  # each ``"?"`` file's :func:`_lstat_id`
    lane: Path | None = None                  # the git dir that ``.git`` names back
    dirs: dict[Path, tuple | None] | None = None  # each step of the way to the common dir,
    #                                         # its ``worktrees/`` and each entry there, the
    #                                         # lane worktree and its git dir: its
    #                                         # :func:`_dir_id` at launch (:func:`_moved`)


def _scan_git(d: Path, target: Path, lane_wt: Path | None, *, made: bool,
              when: str) -> _GitLinks | None:
    """Read what tells git where the target checkout's repository is, by ONE rule for the
    hold before Do and the record at launch, and return it — or :class:`DoRefused`. ``None``
    for a target that is no git checkout. Runs no git: git follows exactly what this checks.

    It refuses on a link a builder could have made on a path git follows
    (:func:`_git_symlinks`), a ``commondir`` in the repository's own git dir (git never writes
    one there), a git dir under ``worktrees/`` that is not git's — every one, whosever it is
    (:func:`_read_entries`) —, a main checkout's ``config.worktree`` that can send the target
    checkout's work tree elsewhere (:func:`_moves_work_tree`), a ``worktrees/`` that cannot be
    listed (never read as empty), a ``.git`` it cannot follow, and a check that cannot finish
    (never taken for a pass). ``lane_wt``, when given, is the lane worktree whose git the
    driver runs next, checked as well: its ``.git`` must lead to its own git dir and back
    (:func:`_lane_git`), and that git dir needs its ``commondir`` and a ``config.worktree``
    that sends its work tree nowhere else. ``made``: this is the record at launch
    (:func:`_git_links`): ``worktree.ensure`` made that lane, so it must have its ``.git``,
    and what stands at each step of the way to every directory the check once the builder
    stops reads, writes or runs git in is recorded too (:attr:`_GitLinks.dirs`), never
    refused on (#1089). ``when`` ends the "was not started" of a refusal line."""
    if not os.path.lexists(target / ".git"):
        return None  # no git checkout (or no checkout): no git metadata, and no lane git
    links: list[Path] = []
    found: list[Path] = []
    entries: list[os.DirEntry] = []
    gitfile = lane = common = None
    try:
        common = _static_common(target, links)
        if common is not None:
            try:
                entries = _worktree_entries(common)
            except OSError as exc:
                raise _unlistable(d, common, exc, when) from exc
            links += _git_symlinks(common, entries)
            if os.path.lexists(common / "commondir"):
                found.append(common / "commondir")
            if lane_wt is not None:
                # The lane `worktree.ensure` resets next: its `.git` names the git dir whose
                # config that reset reads.
                gitfile = Path(lane_wt) / ".git"
                astray, lane = _lane_git(Path(lane_wt), common, links)
                if astray or (made and lane is None):
                    found.append(gitfile)
            seen, ids, bad = _read_entries(common, entries, lane, lane_wt)
            found += bad
            # The main checkout's own settings: git reads them in the target checkout, and
            # `git worktree add` run there copies them into the git dir it adds.
            main = common / "config.worktree"
            seen[main] = _link_state(main, _CONFIG_READ_MAX)
            if seen[main] == "?":
                ids[main] = _lstat_id(main)
            if _moves_work_tree(seen[main], common, target):
                found.append(main)
            if gitfile is not None:
                seen[gitfile] = _link_state(gitfile)
    except DoRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — a check that cannot finish refuses
        raise _refuse(d, f"the git files of {json.dumps(str(target))} that say where each "
                         "worktree's repository is could not all be checked "
                         f"({json.dumps(repr(exc))}); the builder was not started{when}. Fix "
                         "what the error names, then re-run.") from exc
    if links:
        raise _refuse(d, f"{json.dumps([str(p) for p in dict.fromkeys(links)])}: "
                         f"{_GIT_LINKED}; then re-run. The builder was not started{when}.")
    if common is None or found:  # no common dir worked out, with no link to blame: the .git
        raise _refuse(d, _not_git_line(found or [target / ".git"], when))
    dirs: dict[Path, tuple | None] | None = None
    if made:
        # `worktrees/` is recorded only if it is there: one made since is new (`_moved`).
        wts = common / "worktrees"
        dirs = {}
        for at in (common, wts if os.path.lexists(wts) else None,
                   *(Path(e.path) for e in entries), lane_wt, lane):
            for step in _steps(Path(at)) if at is not None else ():
                if step not in dirs:
                    dirs[step] = _dir_id(step)
    return _GitLinks(common, seen, gitfile, ids, lane, dirs)


def _git_hold_before_do(d: Path, cfg: Config, target: Path, *, lane: bool) -> None:
    """Refuse to start Do — before ``worktree.ensure`` runs the first git command — while the
    target's git metadata holds what would point the driver's own git elsewhere, or what git
    never leaves there (:func:`_scan_git`). What the check after a builder could not put back
    holds every later Do here until it is moved out.

    :func:`do_build` makes it before Do writes anything, with ``lane`` False: the lane's own
    state is left out then, since whoever holds the lane lock may be part-way through making
    or removing it. :func:`_do_build_command` makes it again with ``lane`` True once that lock
    is held, right before ``worktree.ensure``: the lane is checked then, and what the first
    check read may have gone stale while Do waited for the lock."""
    _scan_git(d, target, worktree._wt_dir(target) if lane and cfg.worktree else None,
              made=False, when=" and the driver ran no git")


def _git_links(d: Path, wt: Path | None, target: Path) -> _GitLinks | None:
    """Record, just before the builder starts and after the last git the driver runs before
    launch, what tells git where the edited tree's repository is — by the hold's own rule
    (:func:`_scan_git`), with the lane ``worktree.ensure`` made — for the check once the
    builder stops (:func:`_git_redirects`). ``None`` for a target that is no git checkout."""
    return _scan_git(d, target, wt, made=True, when="")


def _moved(links: _GitLinks, p: Path) -> Path | None:
    """The first step of the way to directory ``p`` (:func:`_steps`) that no longer stands as
    it did when the builder launched (#1089), or None when each still does. A step recorded
    then (:attr:`_GitLinks.dirs`) must be the same file now (:func:`_dir_id`), so a link on
    the way that was there then is gone through as then; one made since (a new
    ``worktrees/``, or a new git dir there) must be a directory itself, never a link.
    Another directory, a link where a directory was or the reverse, nothing, or a step that
    cannot be read is that step — and with nothing recorded, ``p`` itself. Never raises."""
    dirs = links.dirs
    if dirs is None:
        return p
    for step in _steps(p):
        now = _dir_id(step)
        if (step in dirs and (dirs[step] is None or now != dirs[step])) \
                or (step not in dirs and (now is None or now[2] != stat.S_IFDIR)):
            return step
    return None


def _name_moved(links: _GitLinks, p: Path, moved: list[Path]) -> bool:
    """Whether directory ``p`` is, or lies beyond, one that no longer stands as it did when
    the builder launched (:func:`_moved`); that one goes into ``moved``, once. The test the
    check after the builder applies before each put-back and each git it runs (#1089)."""
    step = _moved(links, p)
    if step is not None and step not in moved:
        moved.append(step)
    return step is not None


def _put_back(p: Path, want: bytes | None) -> bool:
    """Make ``p`` read ``want`` again, or be gone when it is ``None``, whatever is there now
    (a file, a link, a directory); True when done. Never raises. A file goes in by one
    rename over what is there, so git never finds the path missing in between."""
    tmp = p.with_name(f"{_COPY_IN_PREFIX}{os.urandom(6).hex()}")
    try:
        if want is not None:
            with open(tmp, "xb") as out:
                out.write(want)
        if (want is None and os.path.lexists(p)) or (os.path.isdir(p)
                                                     and not os.path.islink(p)):
            aside = p.with_name(f"{_REMOVING_PREFIX}{os.urandom(8).hex()}")
            os.rename(p, aside)
            with contextlib.suppress(Exception):
                if aside.is_dir() and not aside.is_symlink():
                    shutil.rmtree(aside)
                else:
                    aside.unlink()
        if want is not None:
            os.replace(tmp, p)
        return True
    except Exception:  # noqa: BLE001 — never raises
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False


def _gitdir_change(entry: Path, now: bytes | str | None, was: bytes | str | None, *,
                   mine: bool, removing: bool) -> str:
    """What the check after the builder does about git dir ``entry``'s ``gitdir`` reading
    ``now`` where it read ``was`` at launch (``None``: no such file, or no such git dir then):
    ``"keep"``, ``"put back"`` (``was``; removed when that was none) or ``"name"`` (copy-in is
    refused and the file left as it is). ``mine``: the git dir of this Do's own lane, which
    nothing but this Do may change while it holds the lane lock. ``removing``: git is removing
    that worktree (:func:`_backlink` reads ``"gone"``).

    What git itself does is kept: ``git worktree move`` or ``repair`` sends a ``gitdir`` to a
    tree that names it back; ``git worktree remove`` / ``prune`` delete it once the tree is
    gone; ``git worktree add`` writes a new one before the tree's ``.git``. Anything else —
    one that is no small regular file, a recorded one sent elsewhere or nowhere, a recorded one
    deleted from a worktree still there — is put back. A new one naming an existing tree
    that does not name it back is only named: there is nothing recorded to put back, and
    removing it could cut short a ``git worktree add`` caught writing its ``.git``."""
    if now == was:
        return "keep"
    if mine or now == "?":
        return "put back"
    if now is None:
        return "put back" if isinstance(was, bytes) and not removing else "keep"
    how = _backlink(entry, now)
    if how == "back":
        return "keep"
    if isinstance(was, bytes):
        return "put back"
    return "keep" if how == "gone" else "name"


def _git_redirects(d: Path, links: _GitLinks | None) -> tuple[list[Path], list[Path]]:
    """Put back, once the builder has stopped and before the driver runs git again, what
    tells git where a repository and its settings are; returns the paths the builder changed
    there (put back or not — copy-in is refused either way) and the links found there.
    Never raises: a check that cannot finish names the common dir as changed.

    The common dir's own ``commondir`` goes first (git never writes one there), then the lane
    worktree's own ``.git`` file, which must read as it did at launch, then the common dir's
    ``config.worktree`` (the main checkout's settings, which ``git worktree add`` copies into
    each new git dir). Then each git dir in ``worktrees/``, none followed through a link a
    builder could have made, every read capped (:func:`_link_state`). Only what git itself
    never does there counts, so another lane's or a person's git running meanwhile is neither
    undone nor refused, and nothing is written into a git dir git is adding or removing:

    * ``commondir`` must read exactly :data:`_COMMONDIR` or as recorded at launch; in another
      worktree's recorded git dir, another spelling of this same repository passes too, as in
      the hold (:func:`_commondir_ok`), and a new git dir's must read exactly
      :data:`_COMMONDIR`. Missing is git's ``worktree add`` (a new git dir, or one still
      missing it at launch) or ``remove`` / ``prune`` (its tree is gone first) under way —
      never in this Do's own lane;
    * ``gitdir`` as :func:`_gitdir_change` says: a ``git worktree move`` or ``repair`` is
      kept;
    * a ``config.worktree`` read as ``"?"`` at launch (too large, or unreadable) must still be
      that same file (or be gone with its worktree); any other may change only as
      :func:`_inert` allows, judged against what was read at launch, so another lane's ``git
      sparse-checkout`` in its own worktree, or — in another worktree's git dir, never the
      lane's or the main checkout's file, which git copies into nothing — a ``git worktree
      add`` copying the settings of the worktree it ran in, is neither put back nor refused.
      Anything else is put back in this Do's own lane only; elsewhere — another worktree, the
      main checkout — it is named and left, since ``git config --worktree`` there may be its
      owner's, and a work tree sent elsewhere holds the next Do (:func:`_scan_git`);
    * this Do's own lane git dir must still be there.

    A link in ``worktrees/`` goes; a ``worktrees/`` that cannot be listed fails the check, so
    copy-in is refused.

    Nothing is put back or removed in or beyond a directory that no longer stands as it did
    when the builder launched (:func:`_moved`, #1089): each such directory is named instead,
    and copy-in is refused. The common dir, the lane worktree and the lane's git dir are held
    to that whatever is found there, for the driver's git goes through them next, and nothing
    in a common dir that moved is read; ``worktrees/`` and every other git dir in it, before
    anything there is listed or read — one replaced by another directory, even one holding
    the same bytes, is named. One git has removed meanwhile (``git worktree remove`` /
    ``prune``) holds nothing to read, and is left to git. A link at the last step — the
    lane's ``.git``, ``worktrees/``, a git dir in it — is still removed or replaced, never
    followed."""
    if links is None:
        return [], []
    common, before, gitfile, lane = links.common, links.seen, links.gitfile, links.lane
    ids = links.ids or {}
    changed: list[Path] = []
    linked: list[Path] = []
    moved: list[Path] = []
    # What `git worktree add` copies into a git dir it adds: the `config.worktree` of the
    # worktree it runs in, any of them — each as read at launch.
    copies = tuple(v for k, v in before.items()
                   if k.name == "config.worktree" and isinstance(v, bytes))

    def through(where: Path) -> bool:
        """Whether directory ``where`` is, or lies beyond, one that no longer stands as it did
        at launch (:func:`_name_moved`): that one is named, and the check goes no further
        there."""
        return _name_moved(links, where, moved)

    def fix(f: Path, want: bytes | None) -> None:
        if through(f.parent):  # never written through: the directory is named instead
            return
        changed.append(f)
        done = ("put back" if want is not None else "removed") if _put_back(f, want) \
            else "it could NOT be put back; move it out by hand before the next Do"
        print(f"leaves: {d.name} — {json.dumps(str(f))}, which git reads to find a repository "
              f"and its settings, was changed while the builder ran; {done}.", file=sys.stderr)

    def leave(f: Path, what: str) -> None:  # refused, but not this Do's to write
        if through(f.parent):  # what was read there is not this repository's
            return
        changed.append(f)
        print(f"leaves: {d.name} — {json.dumps(str(f))} {what}; it was left as it is (not this "
              "Do's lane: its owner may have done it) — check it before git runs there again.",
              file=sys.stderr)

    def settings_kept(f: Path, *, removing: bool, copied: bool) -> bool:
        """Whether config.worktree ``f`` changed only as git or its owner's sparse checkout
        would have it, against its launch reading — and, when ``copied`` (a git dir ``git
        worktree add`` may have filled), against git's copy of each launch reading."""
        was, now = before.get(f), _link_state(f, _CONFIG_READ_MAX)
        if was == "?":  # no content was read at launch: the same file, or gone with it
            return (now == "?" and _lstat_id(f) == ids.get(f)) or (now is None and removing)
        return now == was or _inert(now, was, copies if copied else ())

    def commondir_kept(p: Path, now: bytes | str | None, *, mine: bool,
                       removing: bool) -> bool:
        """Whether git dir ``p``'s ``commondir`` reads as git leaves it: ``../..``, as it read
        at launch, missing while git adds or removes another worktree, or — in another
        worktree's recorded git dir — another spelling of this same repository, as the hold
        takes it (:func:`_commondir_ok`). A new git dir's must be exactly ``../..``."""
        f = p / "commondir"
        recorded, was = f in before, before.get(f)
        if now == _COMMONDIR or (recorded and isinstance(now, bytes) and now == was):
            return True
        if now is None:
            return not mine and (was is None or removing)
        return recorded and not mine and _commondir_ok(p, now, common, missing_ok=False)

    try:
        own, wts = common / "commondir", common / "worktrees"
        # The common dir, where all but the lane's `.git` lies, and the lane worktree, where
        # that does: neither is written in unless it is the one recorded at launch.
        in_common = not through(common)
        if in_common and os.path.lexists(own):  # none at launch (`_scan_git` refused one)
            fix(own, None)
        if gitfile is not None and not through(gitfile.parent) \
                and _link_state(gitfile) != before.get(gitfile):
            fix(gitfile, before[gitfile] if isinstance(before.get(gitfile), bytes) else None)
        if in_common and not settings_kept(common / "config.worktree", removing=False,
                                           copied=False):
            leave(common / "config.worktree", "— the main checkout's own settings — changed "
                  "while the builder ran to a setting that is not sparse checkout's")
        # `worktrees/` and each git dir in it are listed and read only while each is the one
        # recorded at launch, or one made since that is a directory itself (`git worktree
        # add`'s): one that is not is named and nothing in it is read. One gone meanwhile —
        # `git worktree remove` / `prune` delete a git dir, and `worktrees/` once emptied —
        # holds nothing to read, and is left to git. A link there is removed below.
        listed = (in_common and os.path.lexists(wts) and not os.path.islink(wts)
                  and not through(wts))
        # Unlistable: raises, so copy-in is refused below.
        entries = [e for e in (_worktree_entries(common) if listed else [])
                   if not e.is_dir(follow_symlinks=False) or not through(Path(e.path))]
        linked = _git_symlinks(common, entries) if in_common else []
        # A link at `worktrees/` is not followed, but removed: git in a lane then fails, closed.
        if in_common and os.path.islink(wts):
            fix(wts, None)
        for entry in entries:
            p = Path(entry.path)
            if not entry.is_dir(follow_symlinks=False):
                if before.get(p) != "?" or os.path.islink(p):
                    fix(p, None)
                continue
            mine = _same(p, lane)
            f_cd, f_gd, f_cw = (p / n for n in _GIT_LINK_FILES)
            cd, gd = _link_state(f_cd), _link_state(f_gd)
            cd_was, gd_was = before.get(f_cd), before.get(f_gd)
            # Git deletes a worktree's tree before its git dir, and prunes a git dir only once
            # its tree is gone: a file missing from such a git dir is git's, not the builder's.
            removing = not mine and _backlink(p, gd_was if gd is None else gd) == "gone"
            if not commondir_kept(p, cd, mine=mine, removing=removing):
                fix(f_cd, cd_was if isinstance(cd_was, bytes) else _COMMONDIR)
            verdict = _gitdir_change(p, gd, gd_was, mine=mine, removing=removing)
            if verdict == "put back":
                fix(f_gd, gd_was if isinstance(gd_was, bytes) else None)
            elif verdict == "name":
                leave(f_gd, "was made while the builder ran and names a tree that does not "
                            "name it back (see `git worktree list`)")
            if settings_kept(f_cw, removing=removing, copied=not mine):
                continue
            if mine:
                cw_was = before.get(f_cw)
                fix(f_cw, cw_was if isinstance(cw_was, bytes) else None)
            else:  # `git config --worktree` there is as much its owner's as the builder's
                leave(f_cw, "changed while the builder ran to a setting that is not sparse "
                            "checkout's nor git's copy of a worktree's own (or, unreadable or "
                            "oversized at launch, is no longer that file)")
        if lane is not None and in_common and not through(lane.parent) \
                and not os.path.lexists(lane):
            # Nothing to put back — its HEAD and index went with it — and git finds no
            # repository in the lane now: the next Do holds until the lane is removed.
            changed.append(lane)
            print(f"leaves: {d.name} — {json.dumps(str(lane))}, the git dir of this Do's lane "
                  "worktree, was deleted while the builder ran; git finds no repository in the "
                  "lane any more.", file=sys.stderr)
        elif lane is not None and in_common:
            through(lane)  # another directory in its place: git in the lane would go there
    except Exception as exc:  # noqa: BLE001 — never raises: an unfinished check is a refusal
        print(f"leaves: {d.name} — could not finish checking the git files under "
              f"{json.dumps(str(common))} after the builder stopped ({json.dumps(repr(exc))}).",
              file=sys.stderr)
        changed.append(common)
    if moved:
        print(f"leaves: {d.name} — {json.dumps([str(p) for p in moved])}: {_GIT_MOVED}.",
              file=sys.stderr)
    if linked:
        print(f"leaves: {d.name} — {json.dumps([str(p) for p in linked])}: {_GIT_LINKED}.",
              file=sys.stderr)
    return list(dict.fromkeys([*moved, *changed])), linked


# ----------------------------------------------------------------------------
# Where a cwd-discovery builder runs, and the claude builder's seeded sandbox (#1054, of #1030
# and #977). A claude builder found its agent, the STOP guard hook and its settings from its
# cwd, which is why it ran from the instance root (#143), where nothing kept it out of any
# bundle. It now runs IN its Do output directory. Before launch the driver seeds that
# directory with the guard hook (where the instance ships it), the `builder` agent read from
# the instance's `.claude/agents/builder.md` in its stock shape, and a fail-closed Claude Code
# sandbox policy. It hands the policy and the agent over by flag with every setting source
# off, so Claude Code loads nothing from a `.claude/` of any directory, the tree it edits
# included. The builder may write the tree it edits, its lane's own git dir, the shared
# object store and its output directory; it may READ its bundle and the instance root, never
# write them. Its argv is screened as a confined Check leaf's is (#936), and #950's probe asks
# first whether the sandbox can start here. Any other `cwd_discovery` family runs in its
# output directory too, with no seed, and says it ran unconfined.
# ----------------------------------------------------------------------------
#: The guard hook as the seed holds it and as the stock ``builder.md`` registers it
#: (``$CLAUDE_PROJECT_DIR/<this>``, its front-matter).
_BUILDER_GUARD = ".claude/hooks/builder_guard.py"
#: Where the seed holds the builder's settings and its agent. Claude Code reads neither from
#: there by itself: the launch hands each over by a flag (``--settings``, ``--agents``).
_BUILDER_SETTINGS = ".claude/settings.json"
_BUILDER_AGENTS = ".claude/agents.json"
#: The one agent the driver delivers: the instance's ``.claude/agents/builder.md``.
_BUILDER_AGENT = "builder"
#: The setting sources a seeded claude builder loads: none. Its settings and agent ride on
#: those flags, so Claude Code loads no ``.claude/`` of a tree ``--add-dir`` grants or of its
#: cwd's parents (no agent, skill, command or hook of theirs), nor the operator's user
#: settings. Only managed policy, the operator's own, still loads. Nor any MCP server
#: (``--strict-mcp-config``: only those ``--mcp-config`` names, which the screen refuses): with
#: every setting source off, Claude Code still loads the claude.ai connectors of the account
#: it runs as, MCP servers whose tools act outside the sandbox and that no ``Edit`` deny
#: covers.
_BUILDER_SCOPE_ARGV = ("--setting-sources", "", "--strict-mcp-config")
#: The instance's own settings files, which a claude builder loaded when it ran from the
#: instance root: project scope, then local scope. Their ``deny`` / ``ask`` rules are merged
#: into the seed (:func:`_instance_rules`); a hook in either refuses Do.
_INSTANCE_SETTINGS = ("settings.json", "settings.local.json")
#: Claude Code tools whose permission rules name a PATH (``Read(.env)``), as opposed to a
#: command (``Bash(sudo:*)``); only those are re-anchored when they are merged in.
_PATH_RULE_TOOLS = frozenset({"Read", "Edit", "Write", "MultiEdit", "NotebookEdit",
                              "Glob", "Grep"})
_PERMISSION_RULE = re.compile(r"(?s)^([A-Za-z]+)\((.*)\)$")
#: The guard hook's command, as the stock ``builder.md`` registers it. ``$CLAUDE_PROJECT_DIR``
#: is the builder's cwd, its output directory, so it names the seeded copy.
_GUARD_COMMAND = f'python3 "$CLAUDE_PROJECT_DIR/{_BUILDER_GUARD}"'
#: The stock guard registration, line by line as ``builder.md.jinja`` renders its ``hooks``
#: block with the comments dropped. The second and fourth open a list item (``- ``); the
#: third and fifth are keys of that item's mapping.
_STOCK_HOOK_LINES = ("PreToolUse:", "- matcher: Bash", "hooks:", "- type: command",
                     f"command: {_GUARD_COMMAND}")
#: The hooks the delivered agent carries when its file registers the stock guard.
_STOCK_HOOKS = {"PreToolUse": [{"matcher": "Bash",
                                "hooks": [{"type": "command", "command": _GUARD_COMMAND}]}]}
#: The front-matter keys of the stock ``builder.md`` (``builder.md.jinja``): any other key
#: refuses Do. ``name``, ``tools`` and ``model`` are one-line scalars; ``description`` one,
#: or a ``>-`` / ``>`` / ``|`` block; ``hooks`` exactly :data:`_STOCK_HOOK_LINES`. Never
#: ``mcpServers``: Claude Code starts the servers an agent handed over by ``--agents`` names
#: for itself even under ``--strict-mcp-config``.
_AGENT_KEYS = ("name", "description", "tools", "model", "hooks")
_AGENT_KEY_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?: (.*))?")
_AGENT_BLOCK_HEADERS = (">-", ">", "|")
#: What a plain one-line scalar may not open with, or hold, to be read here as written.
_AGENT_INDICATORS = tuple("[]{},#&*!|>%@`'\"")
#: The read-only tools a seeded builder may use anywhere, as the template's own settings
#: allow them: its brief and what its prompt names lie outside its working directories, in
#: the bundle and the instance root. Every deny still wins, and a settings file handed over
#: by ``--settings`` is honoured whether Claude Code trusts the workspace or not.
_READ_TOOLS = ("Read", "Grep", "Glob")
#: Entries of the edited tree's git dirs that hold code git runs, denied by SPELLING whether
#: or not they exist: nothing is made in a git dir to deny it.
_GIT_DENIED = ("hooks", "config.worktree", "modules")
#: …and those denied only where they exist: git runs no repository beside an empty
#: ``commondir``, and Claude Code's Linux sandbox blocks a denied path that is not there with
#: an empty placeholder while a command runs.
_GIT_DENIED_IF_THERE = ("config", "commondir", "gitdir")
#: Of the common dir every lane shares, what ``git add`` / ``git commit`` in a lane write:
#: the object store, and nothing else (#1052 makes it safe to share). The lane's HEAD is
#: detached at launch (#1052), so a commit moves it, in the lane's own git dir. No shared ref
#: (a branch, a tag, a remote-tracking ref, ``packed-refs``) lies in any place it writes.
_GIT_SHARED = ("objects",)
#: The flow environment a seeded claude builder is refused under, beside :data:`_REFUSED_ENV`:
#: each keeps Claude Code from running the hooks the driver hands it by flag, the guard's
#: among them. Only the NAME is ever reported.
_UNHOOKED_ENV = {
    "CLAUDE_CODE_SIMPLE": "Claude Code's bare mode, which fires no settings or agent hook",
    "CLAUDE_CODE_SAFE_MODE": "Claude Code's safe mode, which runs only managed hooks and ignores "
                             "`--agents`",
}
#: The permission modes a claude builder may name: those that keep the seed in force — its
#: deny rules, the sandbox, the instance's ``ask`` rules and the guard hook. A mode joins only
#: on the evidence of the live probe runner
#: (``RealClaudeSandbox.test_a_permission_mode_keeps_the_seed``), run and judged as docs 04
#: "Checking a permission mode by hand" says; for ``auto`` that evidence is recorded on the PR
#: for #1138. ``bypassPermissions`` (what ``--dangerously-skip-permissions`` asks for too)
#: and any mode not listed refuse Do; a mode is matched exactly.
_BUILDER_PERMISSION_MODES = frozenset({"default", "acceptEdits", "plan", "dontAsk", "auto"})
#: How an MCP server's tools are named (``mcp__<server>`` / ``mcp__<server>__<tool>``), read
#: without regard to case: a claude builder's ``--allowedTools`` may allow none of them.
_MCP_TOOL = "mcp__"
#: The flags that run Claude Code headless, the only way it reads ``--agents`` from a file.
_PRINT_FLAGS = ("-p", "--print")
#: This Do's tool cache (``XDG_CACHE_HOME``, ``PRE_COMMIT_HOME``), inside its own output
#: directory, where no other Do's builder writes. Made only for a sandboxed claude builder,
#: and then, with its seed, recorded as the driver's (:func:`_seed_record`).
_TOOL_CACHE = ".pdca-tool-cache"
#: The characters an output directory's name may hold for :func:`_all_but` to leave it out
#: alone (``issue_<id>-`` and ``mkdtemp``'s ``[a-z0-9_]``): each is one UTF-16 code unit, and
#: none is a character Claude Code's rule matcher reads otherwise inside a class.
_PORTABLE = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._-")
#: The instance's project instructions, which a claude builder loaded as project memory when
#: it ran from the instance root: its prompt names each one the instance holds, read-only.
_INSTANCE_INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md")


class _Launch(NamedTuple):
    """How :func:`_builder_launch` runs this Do's builder."""
    workdir: Path
    extra: list[str]
    unconfined: str                            # "" when a sandbox bounds it, else why none does
    profile: families.FamilyProfile | None     # what it spawns on: claude's built-in, or the one
                                               # a codex argv was read on (#1031); None: its own
    seed: _Seed | None = None                  # what the driver seeded in its output directory
    tmp: Path | None = None                    # its TMPDIR, removed once it stops (#1031)
    drop_env: tuple[str, ...] = ()             # what it must not inherit (#1098)


def _claude_builder(profile: families.FamilyProfile) -> bool:
    """Whether this builder gets the claude seed: a builder of the ``claude`` family."""
    return profile.name == "claude"


def _builder_sandboxed(cfg: Config, profile: families.FamilyProfile) -> bool:
    """Whether this builder runs under the seeded Claude Code sandbox: a claude builder, and
    no ``[leaves.builder] sandbox = false``."""
    return _claude_builder(profile) and cfg.builder_sandbox


def _guard_left_behind(profile: families.FamilyProfile) -> bool:
    """Whether this builder's own STOP hook (``native_guard``) is left where it no longer
    runs: a ``cwd_discovery`` family other than claude finds its hooks from its cwd, which
    was the instance root and is now its Do output directory (:func:`_builder_launch`), where
    no hook of the instance's is. It gets the driver's ``gh`` PATH shim in that hook's place,
    as a family with none does. A claude builder's hook is the driver's to hand it
    (``--agents``)."""
    return profile.native_guard and profile.cwd_discovery and not _claude_builder(profile)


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


def _unconfinable_builder_argv(builder: LeafConfig) -> str:
    """Why a claude builder's CONFIGURED argv — ``[leaves.builder]``, a routed variant's, an
    escalation rung's — could undo the seed the driver hands it, or ``""``.

    First ``--add-dir``, in either spelling and to any directory: the driver grants the
    builder its write roots itself (:func:`_builder_launch`), and a directory its argv named
    would be one more, outside them. Then the shapes a confined Check leaf may have
    (:func:`_unconfinable_argv`, docs 05 "The leaf sandbox"): no ``--settings``,
    ``--setting-sources``, ``--agents``, ``--dangerously-skip-permissions`` or wrapper, since
    only the driver hands Claude Code settings and agents. Then no MCP tool
    (:data:`_MCP_TOOL`) among what ``--allowedTools`` / ``--allowed-tools`` allow: the driver
    starts no MCP server (:data:`_BUILDER_SCOPE_ARGV`) and allows none. Then a
    ``--permission-mode`` of :data:`_BUILDER_PERMISSION_MODES`, no ``model`` / ``effort`` /
    ``agent`` key opening with ``-``, and no agent but :data:`_BUILDER_AGENT`, the one the
    driver delivers. Word by word, no shell parsing."""
    words = [str(word) for word in builder.argv]
    for i, word in enumerate(words):
        if word == "--add-dir" or word.startswith("--add-dir="):
            return (f"argv[{i}] {_quoted(word)} grants it a directory of its own choosing; the "
                    "driver grants it the tree it edits, what of that tree's git dirs a commit "
                    "writes and its output directory itself, and any other directory would be "
                    "writable to it")
    if why := _unconfinable_argv(words):
        return why
    for option in ("--allowedTools", "--allowed-tools"):
        for listed in _option_values(words, option):
            # Split on every comma and blank, a rule's parentheses not spared: a piece that
            # merely could be read as an MCP tool refuses too (fail closed).
            for tool in re.split(r"[\s,]+", listed):
                if tool.lower().startswith(_MCP_TOOL):
                    return (f"its `{option}` allows the MCP tool {_quoted(tool)}: an MCP "
                            "server runs outside the builder's sandbox and no `Edit` deny "
                            "covers its tools, so the driver starts none "
                            "(`--strict-mcp-config`) and allows none")
    for mode in _option_values(words, "--permission-mode"):
        if mode not in _BUILDER_PERMISSION_MODES:
            return (f"its `--permission-mode` {_quoted(mode)} is not one of "
                    f"{', '.join(sorted(_BUILDER_PERMISSION_MODES))}, which keep the seeded "
                    "deny rules in force")
    for name in _LEAF_VALUE_KEYS:
        if str(getattr(builder, name, "") or "").startswith("-"):
            return (f"its `{name}` key opens with `-`, so the harness would hand Claude Code "
                    "an option where it passes that key's value")
    for agent in [*_option_values(words, "--agent"), str(builder.agent or "")]:
        if agent and agent != _BUILDER_AGENT:
            return (f"it runs as the agent {_quoted(agent)}, but the driver hands Claude Code "
                    f"only `{_BUILDER_AGENT}` (.claude/agents/{_BUILDER_AGENT}.md), so that "
                    "agent would not resolve, and no guard hook of its would run")
    return ""


def _argv_refusal(why: str) -> str:
    return (f"the claude builder's argv could undo the seed the driver hands it: {why}. It "
            "was not started. Give it an argv docs 04 lists (\"Where the claude builder "
            "runs\").")


def _builder_not_headless(builder: LeafConfig) -> str:
    """Why a claude ``builder`` would not run headless, or ``""``. The driver hands Claude Code
    the ``builder`` agent as a file (``--agents <file>``), which it reads only under ``--print``
    (``claude --help``: "or with --print the path to a file that holds one"): in an interactive
    session, or with no ``-p`` / ``--print`` in its argv, that agent — its role and the guard
    hook it carries — would not load. ``builder`` is the leaf :func:`select_builder` chose: a
    routed variant or an escalation rung that sets no ``interactive`` or ``argv`` of its own
    inherits ``[leaves.builder]``'s (:func:`_leaf_from_spec`)."""
    if builder.interactive:
        return "it is `interactive = true`"
    if not any(str(word) in _PRINT_FLAGS for word in builder.argv):
        return "its argv has no `-p` (or `--print`)"
    return ""


def _sandbox_host_problem(platform: str | None = None) -> str:
    """Why Claude Code's sandbox cannot start on this host, or ``""`` — by the checks behind
    the REQUIRED rows of ``pdca doctor``'s leaf sandbox, never a second: a tool of
    :data:`doctor._SANDBOX_DEPS` (``bwrap``, ``socat``) missing from the PATH a claude leaf
    gets (:func:`doctor._have`; with ``failIfUnavailable`` Claude Code then refuses to start),
    then #950's probe (:func:`doctor._nested_userns_probe`; every Bash call dies). What keeps a
    check from answering is a problem too: fail closed. Linux only: elsewhere the sandbox
    needs none of these (macOS's is Seatbelt). ``platform`` is injected for tests."""
    if not (platform or sys.platform).startswith("linux"):
        return ""
    from . import doctor  # lazy: doctor imports leaves lazily as well
    try:
        missing = {tool: package for tool, (_why, package) in doctor._SANDBOX_DEPS.items()
                   if not doctor._have(tool)}
    except Exception as exc:  # noqa: BLE001 — a check that cannot answer fails closed
        return (f"its dependencies ({', '.join(doctor._SANDBOX_DEPS)}) could not be looked up "
                f"({type(exc).__name__}: {exc})")
    if missing:
        rows = ", ".join(f"`{tool}`" for tool in missing)
        return (f"{rows} {'is' if len(missing) == 1 else 'are'} not on the PATH a claude leaf "
                f"gets (`pdca doctor`'s {rows} row{'s' if len(missing) > 1 else ''}, which it "
                f"requires). Fix: sudo apt install {' '.join(missing.values())}")
    try:
        status, hint = doctor._nested_userns_probe()
    except Exception as exc:  # noqa: BLE001 — a probe that cannot answer fails closed
        status, hint = doctor.MISSING, f"the probe could not run ({type(exc).__name__}: {exc})"
    if status == doctor.OK:
        return ""
    said = " ".join(str(hint or status).split()).rstrip(".")
    fix = "" if doctor._USERNS_FIX in said else f". Fix: {doctor._USERNS_FIX}"
    return (f"#950's probe (`pdca doctor`'s `nested user namespaces (bwrap)` row) says: "
            f"{said}{fix}")


def _builder_sandbox_hold(d: Path, cfg: Config, builder: LeafConfig) -> None:
    """Refuse to start Do — before the lane lock, ``worktree.ensure`` or any other git, before
    it writes anything or counts an attempt — for a claude ``builder`` (the routed variant or
    escalation rung :func:`select_builder` chose) whose seed could not hold: an argv that could
    undo it (:func:`_unconfinable_builder_argv`); a builder that would not run headless, so the
    agent it is handed would not load (:func:`_builder_not_headless`); a flow variable that
    keeps the seed from loading (:func:`_unconfinable_env`) or the hooks it hands over from
    running (:data:`_UNHOOKED_ENV`); an instance whose config alone could never be seeded — its
    ``builder.md``, its settings files or its guard hook (:func:`_builder_inputs`, read again
    when the seed is written). Under its sandbox, also a host where that sandbox cannot start:
    a dependency ``pdca doctor`` requires missing, or #950's probe failing
    (:func:`_sandbox_host_problem`). With ``[leaves.builder] sandbox = false`` the seed is
    still handed over, so all but the host check still apply."""
    profile = cfg.profile(builder)
    if not _claude_builder(profile):
        return
    if why := _unconfinable_builder_argv(builder):
        raise _refuse(d, _argv_refusal(why))
    if why := _builder_not_headless(builder):
        raise _refuse(d, f"the claude builder would not run headless: {why}. The driver hands "
                         "it its `builder` agent, with the guard hook on it, as a file "
                         "(`--agents <file>`), which Claude Code reads only under `-p`, so it "
                         "would run with neither; it was not started. Run it headless: "
                         "`interactive = false` and `-p` in its argv, as the template's is.")
    if why := _unconfinable_env(os.environ):
        raise _refuse(d, f"{why}: the seed the driver hands the claude builder would not "
                         "load, and it is never run without it; it was not started.")
    for name, why in _UNHOOKED_ENV.items():
        if os.environ.get(name):
            raise _refuse(d, f"the flow's environment sets `{name}`, {why}, so the guard hook "
                             "the driver hands the claude builder would not run; unset it for "
                             "the flow. It was not started.")
    _builder_inputs(d, cfg)
    if not _builder_sandboxed(cfg, profile):
        return
    if problem := _sandbox_host_problem():
        raise _refuse(d, "Claude Code's sandbox cannot start on this host, so the claude "
                         "builder would refuse to start or every Bash call it made would die; "
                         f"it was not started. {problem.rstrip('.')}. Or, on a host where that "
                         "is not possible, set `[leaves.builder] sandbox = false` in pdca.toml: "
                         "the builder then runs with no sandbox, and every Do says so.")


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


def _class_without(c: str) -> str:
    """A bracket class of EVERY UTF-16 code unit but ``/`` and the :data:`_PORTABLE` ``c`` in
    either letter case. Claude Code's rule matcher has no negated class (a leading ``!`` or
    ``^`` is a member), matches one code unit at a time and ignores case, so a class that held
    ``c``'s other case would match ``c`` too. Written as ranges from U+0001 to U+FFFF whose
    ends are raw characters: ``/`` and ``c`` are never an end, so neither is any of
    ``] \\ * ? /``, the characters that matcher reads otherwise inside a class. A character
    above U+FFFF is two code units, each in a range."""
    skip = sorted({ord("/"), ord(c.lower()), ord(c.upper())})
    out, lo = "", 1
    for s in [*skip, 0x10000]:         # the code unit past the last ends the last range
        if lo < s:
            out += chr(lo) if lo == s - 1 else f"{chr(lo)}-{chr(s - 1)}"
        lo = s + 1
    return out


def _all_but(name: str) -> list[str] | None:
    """Gitignore patterns for ONE path segment that, together, match every name but ``name``,
    what exists now and what is made later: every shorter or longer name, and every name as
    long that differs from it at one place, by any character (:func:`_class_without`), so a
    name holding a space, ``é`` or an emoji is matched as well as a portable one. None when
    ``name`` holds a character outside :data:`_PORTABLE`, which no class can leave out alone.
    What these miss is a name that differs from it only by letter case: Claude Code matches a
    rule without regard to case, so no rule can match such a name and not ``name`` too. No
    Do's directory is one (``mkdtemp`` writes lower case), and the builder can make none: its
    sandbox grants it no write in the output base, and its file tools write nowhere outside
    its working directories."""
    if not name or any(c not in _PORTABLE for c in name):
        return None
    n = len(name)
    found = ["?" * k for k in range(1, n)] + ["?" * (n + 1) + "*"]
    found += ["?" * i + f"[{_class_without(c)}]" + "?" * (n - 1 - i) for i, c in enumerate(name)]
    return found


def _output_base_denies(cfg: Config, staging: Path) -> tuple[list[str], list[Path]]:
    """The ``Edit`` denies on the Do output base but this Do's own directory ``staging``, and
    the entries the base holds now (each denied by its own spelling too): another Do's output
    directory is what that Do's copy-in reads, and a file made there later
    (``<instance>.pdca-do/CLAUDE.md``) would lie above every builder's cwd. Patterns
    (:func:`_all_but`) cover what is made after launch, whatever its name holds; a deny on the
    base itself would deny ``staging`` too, as a deny wins over any grant. Raises ``OSError``
    when the base cannot be listed (what is in it could not be denied) or ``staging``'s name
    holds a character no pattern can leave out."""
    base = _output_base(cfg)
    own = staging.name
    siblings = [base / name for name in sorted(os.listdir(base)) if name != own]
    patterns = _all_but(own)
    if patterns is None:
        raise OSError(f"the output directory's name {json.dumps(own)} holds a character no "
                      "deny rule can leave out alone; rename the bundle")
    rules = [rule for p in siblings for rule in _edit_rules(p)]
    for s in _plain(base):
        w = _rule_path(str(s)).rstrip("/")
        rules += [f"Edit(/{w}/{pat}{tail})" for pat in patterns for tail in ("", "/**")]
    return rules, siblings


def _git_denies(links: _GitLinks | None) -> tuple[list[Path], list[Path]]:
    """``(what it writes, what is denied)`` in the git dirs of the tree the builder edits,
    read from what #1029 recorded at launch (:func:`_git_links`): no git is run. Granted, so
    ``git add`` / ``git commit`` work: for a lane, its own git dir and, of the common dir it
    shares with every other lane, only :data:`_GIT_SHARED` — no shared ref, and no lane
    another Do adds while it runs, lies in a place it writes; with no lane, the common dir
    (a target checkout edited in place: its ``.git``, which lies in the tree anyway).
    Denied in the lane's git dir and the common dir: :data:`_GIT_DENIED` by spelling and
    :data:`_GIT_DENIED_IF_THERE` where they are. For a lane also the primary checkout's own
    ``HEAD`` and ``index``, every other lane's git dir there now and the lane's ``.git`` file;
    with no lane, ``worktrees/`` whole, where it is."""
    if links is None:
        return [], []
    common, lane = links.common, links.lane
    gits = list(dict.fromkeys(g for g in (lane, common) if g is not None))
    denied = [g / name for g in gits for name in _GIT_DENIED]
    denied += [g / name for g in gits for name in _GIT_DENIED_IF_THERE
               if os.path.lexists(g / name)]
    if lane is None:
        if os.path.lexists(common / "worktrees"):
            denied.append(common / "worktrees")
        return _git_writes(links), list(dict.fromkeys(denied))
    denied += [common / name for name in ("HEAD", "index") if os.path.lexists(common / name)]
    denied += [Path(e.path) for e in _worktree_entries(common) if not _same(Path(e.path), lane)]
    if links.gitfile is not None:
        denied.append(links.gitfile)
    return _git_writes(links), list(dict.fromkeys(denied))


def _git_writes(links: _GitLinks | None) -> list[Path]:
    """What ``git add`` / ``git commit`` write in the git dirs of the tree the builder edits
    (:func:`_git_denies`): for a lane its own git dir and, of the common dir, only
    :data:`_GIT_SHARED`; with no lane, the common dir. Granted to a claude builder, beside its
    denies, and to a codex one (#1031), whose sandbox takes no deny: what git there reads as a
    repository's location and settings is checked once it stops either way (#1029)."""
    if links is None:
        return []
    common, lane = links.common, links.lane
    if lane is None:
        return [common]
    return [lane, *(common / name for name in _GIT_SHARED if os.path.isdir(common / name))]


def _anchored_rule(rule: str, root: Path) -> list[str]:
    """``rule`` as it read when the builder ran with ``root`` as its cwd and project root.

    A Claude Code path rule is absolute (``//abs``), home-relative (``~/x``), relative to the
    settings file's project root (``/x``) or relative to the cwd (``x``, ``./x``). The last two
    would now aim at the output directory instead, so they are rewritten as absolute under
    ``root``, in each spelling of :func:`_plain`. A name with no slash inside it (``.env``)
    matches at any depth, so it becomes ``<root>/**/.env``. Any other rule — a Bash command, a
    domain, an absolute or home path — comes back unchanged."""
    m = _PERMISSION_RULE.match(rule.strip())
    if not m or m.group(1) not in _PATH_RULE_TOOLS:
        return [rule]
    tool, spec = m.group(1), m.group(2)
    if not spec or spec.startswith(("//", "~")):
        return [rule]
    if spec.startswith("./"):
        rel = spec[2:]
    elif spec.startswith("/"):
        rel = spec.lstrip("/")
    elif "/" in spec.rstrip("/"):
        rel = spec
    else:
        rel = f"**/{spec}"
    return [f"{tool}(/{_rule_path(str(s)).rstrip('/')}/{rel})" for s in _plain(root)]


class _InstanceRules(NamedTuple):
    """The instance's own rules, merged into a claude builder's seed (:func:`_instance_rules`)."""
    deny: list[str]
    ask: list[str]


def _named_hooks(hooks) -> str:
    """The hooks of a settings ``hooks`` value, named for a refusal, whatever its shape: each
    event, quoted, with the commands (or types) it registers, cut short — and, where the value,
    an event's entries or a hook in one is not the shape Claude Code reads (an object of events,
    each a list of ``{"matcher": …, "hooks": [{"type": …, "command": …}]}``), what is there
    instead, as JSON, cut short. It names them, never judges one: any hook there refuses
    (:func:`_instance_rules`). Never raises, so a malformed declaration refuses on its file's
    line like any other."""
    def shown(value) -> str:
        try:
            said = json.dumps(value)
        except (TypeError, ValueError, RecursionError):  # loaded JSON: deep nesting, at most
            said = f"a {type(value).__name__} too deep to show"
        said = said if len(said) <= 120 else said[:120] + "…"
        return "`" + said.replace("<!--", "<! --") + "`"

    if not isinstance(hooks, dict):
        return f"a `hooks` value that is no object of events: {shown(hooks)}"
    said = []
    for event, entries in hooks.items():
        found = []
        for entry in entries if isinstance(entries, list) else [entries]:
            listed = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(listed, list):
                found.append(f"an entry that holds no list of hooks: {shown(entry)}")
                continue
            for hook in listed:
                run = (hook.get("command") or hook.get("type")) if isinstance(hook, dict) else None
                found.append(_quoted(run[:120]) if isinstance(run, str) and run
                             else f"a hook that names no command: {shown(hook)}")
        said.append(f"{_quoted(str(event)[:120])}: {', '.join(found) or 'no hook'}")
    return "; ".join(said)


def _instance_rules(cfg: Config) -> _InstanceRules:
    """The ``permissions.deny`` and ``permissions.ask`` rules of the instance's own settings
    files (:data:`_INSTANCE_SETTINGS`), which a claude builder loaded when it ran from the
    instance root: ``deny`` on ``sudo`` and on reading ``.env`` or key files, ``ask`` on ``gh
    pr ready`` / ``merge`` / ``release`` (in ``-p`` mode an ``ask`` is a refusal). It now loads
    only its seed (:data:`_BUILDER_SCOPE_ARGV`), so they are merged there, path rules made
    absolute (:func:`_anchored_rule`). ``allow`` is not: it only widens.

    Raises ``ValueError`` (or ``OSError``) when such a file is there but cannot be read as
    settings — a link that leads nowhere, no regular file (a directory, a FIFO), a file the
    driver may not read, malformed JSON — or registers a hook: a hook runs outside the
    builder's sandbox, and none is ever carried into the seed or silently dropped. So does a
    ``"hooks": null``, which supplies no event object: only a ``hooks`` key that is absent,
    or ``{}``, registers none. Only a name with nothing at it, not even a link, means there is
    no such file. A ``.claude`` that is there but is not a directory refuses too."""
    deny: list[str] = []
    ask: list[str] = []
    claude = Path(cfg.root) / ".claude"
    if os.path.lexists(claude) and not claude.is_dir():
        raise ValueError(f"{claude} is there but is not a directory the settings can be read in")
    for name in _INSTANCE_SETTINGS:
        src = claude / name
        try:
            mode = os.stat(src).st_mode  # through a link: one that leads nowhere raises
        except FileNotFoundError:
            if os.path.lexists(src):
                raise ValueError(f"{src} is a link that leads nowhere") from None
            continue  # nothing there: no settings of that name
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
        if "hooks" in data and data["hooks"] is None:
            # Not "no hooks": a declaration with no event object in it, which Claude Code
            # does not read as settings either. What it was meant to register is unknown.
            raise ValueError(f"{src} sets `\"hooks\": null`, so no event object was supplied "
                             "where its hooks are declared, and the driver cannot tell what "
                             "that file registers; remove the key, or give it an object of "
                             "events (`{}` for none)")
        if data.get("hooks", {}) != {}:
            raise ValueError(f"{src} registers hooks ({_named_hooks(data['hooks'])}): a hook "
                             "runs outside the claude builder's sandbox, and the driver neither "
                             "carries one into its seed nor drops one; move it out of that "
                             "file")
        perms = data.get("permissions") or {}
        if not isinstance(perms, dict):
            raise ValueError(f"`permissions` in {src} is not an object")
        for key, out in (("deny", deny), ("ask", ask)):
            listed = perms.get(key) or []
            if not isinstance(listed, list) or not all(isinstance(r, str) for r in listed):
                raise ValueError(f"`permissions.{key}` in {src} is not a list of rules")
            for rule in listed:
                out += _anchored_rule(rule, Path(cfg.root))
    return _InstanceRules(list(dict.fromkeys(deny)), list(dict.fromkeys(ask)))


def _agent_scalar(text: str) -> str | None:
    """A one-line YAML scalar as the stock ``builder.md`` writes one, read exactly, or None:
    a JSON-escaped double-quoted string, a single-quoted one (``''`` a quote), or a plain
    value that opens with no YAML indicator and holds no ``: `` or `` #``."""
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            value = json.loads(text)
        except ValueError:
            return None
        return value if isinstance(value, str) else None
    if len(text) >= 2 and text[0] == text[-1] == "'":
        inner = text[1:-1]
        return None if inner.replace("''", "").count("'") else inner.replace("''", "'")
    if (not text or text.startswith(_AGENT_INDICATORS) or text in ("-", "?", ":")
            or text.startswith(("- ", "? ", ": ")) or ": " in text or " #" in text
            or text.endswith(":")):
        return None
    return text


def _stock_hooks_end(fm: list[tuple[int, int, str]], k: int) -> int:
    """Where the stock guard registration that opens after the ``hooks:`` line ``fm[k]`` ends,
    or raises ``ValueError`` naming the hook event and what the block registers from the first
    line that is not that registration (:data:`_STOCK_HOOK_LINES`) on. ``fm`` holds the
    front-matter's structural lines as ``(line number, column, text)``, blank and comment lines
    dropped. Any indentation is read, as long as each level nests in the last: the list items
    deeper than their key, and each item's second key where its first key begins."""
    block_end = next((j for j in range(k + 1, len(fm)) if fm[j][1] == 0), len(fm))

    def named(j: int) -> str:
        """The block from ``fm[j]`` to its end, as read: what it registers, named."""
        said = " ".join(text for _number, _col, text in fm[j:block_end])
        return _quoted(said if len(said) <= 400 else said[:400] + "…")

    def event(j: int) -> str:
        """The hook event the block's line ``fm[j]`` falls under, as read: the key of the last
        line at or above it on the block's first level, where its events are."""
        top = fm[k + 1][1]
        text = next(fm[i][2] for i in range(j, k, -1) if fm[i][1] <= top)
        return _quoted(text.split(":", 1)[0].strip()[:120])

    lines = fm[k + 1:min(block_end, k + 1 + len(_STOCK_HOOK_LINES))]
    if not lines:
        raise ValueError("its `hooks` block names no hook event, so it is not the stock guard "
                         "registration")
    if len(lines) < len(_STOCK_HOOK_LINES):
        raise ValueError(f"its `hooks` block is not the stock guard registration: under the "
                         f"event {event(k + 1)} it registers {named(k + 1)}")
    at_key = 0                                   # where the next key must begin, once known
    parent = 0                                   # the column of the line it nests in
    for j, ((number, col, text), want) in enumerate(zip(lines, _STOCK_HOOK_LINES), k + 1):
        item = want.startswith("- ")
        body = text[1:].lstrip(" ") if item and text.startswith("-") else text
        ok = (text.startswith("- ") if item else True) and body == (want[2:] if item else want)
        if at_key:
            ok = ok and col == at_key
            at_key = 0
        else:
            ok = ok and col > parent
        if not ok:
            raise ValueError(f"its `hooks` block is not the stock guard registration: under the "
                             f"event {event(j)}, from line {number} it registers {named(j)}")
        if item:
            at_key = col + len(text) - len(body)  # the item's mapping begins after `- `
        parent = col
    end = k + 1 + len(_STOCK_HOOK_LINES)
    if end < block_end:
        raise ValueError(f"its `hooks` block holds more than the stock guard registration: "
                         f"under the event {event(end)}, from line {fm[end][0]} it registers "
                         f"{named(end)}")
    return end


def _builder_agent(cfg: Config) -> tuple[dict, bool]:
    """The instance's ``.claude/agents/builder.md`` as ``--agents`` takes it, and whether it
    registers the guard hook — or ``ValueError`` / ``OSError``: no such file, or one this does
    not classify as the stock shape.

    Not a YAML parser: a narrow, fail-closed check of the shape ``builder.md.jinja`` renders.
    Blank lines and full-line ``#`` comments, at any indentation, are ignored. Top-level keys
    come in any order, each at most once, drawn from :data:`_AGENT_KEYS`; ``name`` (which must
    be ``builder``), ``tools`` and ``model`` are one-line scalars (:func:`_agent_scalar`);
    ``description`` is one too, or a ``>-`` / ``>`` / ``|`` block whose indented lines are
    taken as opaque text; ``hooks``, if there, is exactly the stock guard registration
    (:func:`_stock_hooks_end`). Its body, below the front-matter, is the agent's prompt. The
    driver builds what it hands Claude Code from what it read: the hooks it delivers are the
    stock registration (:data:`_STOCK_HOOKS`) or none, so nothing this misreads can deliver
    a hook."""
    path = Path(cfg.root) / ".claude" / "agents" / f"{_BUILDER_AGENT}.md"
    if not path.is_file():
        raise OSError(f"{path} is missing, so the `{_BUILDER_AGENT}` agent would not resolve")
    try:
        lines = [line.rstrip() for line in path.read_text(encoding="utf-8").split("\n")]
    except ValueError as exc:  # UnicodeDecodeError is one
        raise ValueError(f"{path} cannot be read as text ({exc})") from None
    if not lines or lines[0] != "---":
        raise ValueError(f"{path}: its first line is not the `---` that opens a front-matter")
    end = next((i for i in range(1, len(lines)) if lines[i] == "---"), None)
    if end is None:
        raise ValueError(f"{path}: its front-matter has no closing `---`")

    def bad(number: int, text: str, what: str) -> ValueError:
        return ValueError(f"{path}: line {number} {_quoted(text)} {what}, which is not the "
                          "stock shape of builder.md")

    fm: list[tuple[int, int, str]] = []          # (line number, column, text)
    for i in range(1, end):
        line = lines[i]
        text = line.lstrip(" \t")
        if not text or text.startswith("#"):
            continue                             # a blank or a full-line comment
        indent = line[:len(line) - len(text)]
        if "\t" in indent:
            raise bad(i + 1, line, "is indented with a tab")
        fm.append((i + 1, len(indent), text))
    found: dict = {}
    hooked = False
    k = 0
    while k < len(fm):
        number, col, text = fm[k]
        m = _AGENT_KEY_LINE.fullmatch(text) if col == 0 else None
        if m is None:
            raise bad(number, text, "is no top-level `key: value`")
        key, value = m.group(1), (m.group(2) or "").strip(" ")
        if key not in _AGENT_KEYS:
            raise bad(number, text, f"sets `{key}`, a key the driver does not deliver (it "
                                    f"delivers {', '.join(_AGENT_KEYS)})")
        if key in found:
            raise bad(number, text, f"sets `{key}` a second time")
        if key == "hooks":
            if value:
                raise bad(number, text, "is not the stock guard registration in block form")
            try:
                k = _stock_hooks_end(fm, k)
            except ValueError as exc:            # named with its source, the file
                raise ValueError(f"{path}: {exc}; a hook other than the stock guard is never "
                                 "carried into the builder's seed nor dropped") from None
            found[key] = hooked = True
            continue
        k += 1
        if key == "description" and value in _AGENT_BLOCK_HEADERS:
            block = []
            while k < len(fm) and fm[k][1] > 0:
                block.append(fm[k][2])
                k += 1
            found[key] = ("\n" if value == "|" else " ").join(block)
            continue
        scalar = _agent_scalar(value)
        if scalar is None:
            raise bad(number, text, "holds no one-line value read here")
        if k < len(fm) and fm[k][1] > 0:
            raise bad(fm[k][0], fm[k][2], f"goes on the value of `{key}` over more lines")
        found[key] = scalar
    if found.get("name") != _BUILDER_AGENT:
        raise ValueError(f"{path}: its `name` is {_quoted(str(found.get('name')))}, not "
                         f"{_quoted(_BUILDER_AGENT)}")
    if not str(found.get("description") or "").strip():
        raise ValueError(f"{path}: it has no `description`, which Claude Code requires")
    agent: dict = {"description": found["description"],
                   "prompt": "\n".join(lines[end + 1:]).strip()}
    if "tools" in found:
        agent["tools"] = [t.strip(" ") for t in found["tools"].split(",") if t.strip(" ")]
    if "model" in found:
        agent["model"] = found["model"]
    if hooked:
        agent["hooks"] = json.loads(json.dumps(_STOCK_HOOKS))
    return agent, hooked


class _BuilderInputs(NamedTuple):
    """What a claude builder's seed carries from the instance's own config
    (:func:`_builder_inputs`)."""
    agent: dict                    # the `builder` agent, as `--agents` takes it
    hooked: bool                   # whether it registers the guard hook
    instance: _InstanceRules       # the deny / ask rules of the instance's settings files
    guard: bytes | None            # the guard hook as read; None where the instance ships none


def _builder_inputs(d: Path, cfg: Config) -> _BuilderInputs:
    """What a claude builder's seed carries from the instance — its ``builder`` agent
    (:func:`_builder_agent`), the rules of its settings files (:func:`_instance_rules`) and its
    guard hook, read whole — or :class:`DoRefused`: a ``builder.md`` that is missing or not the
    stock shape; instance settings that cannot be read, or that register a hook; an agent that
    registers the guard while ``.claude/hooks/builder_guard.py`` is missing; a guard there that
    the agent does not register, or that cannot be read. Only the instance's config decides
    these, so the hold reads them before the lane lock and any git
    (:func:`_builder_sandbox_hold`): such a Do refuses before it touches the lane. The seed
    reads them again as it is written (:func:`_seed_claude_builder`), so what is seeded is what
    was read then."""
    root = Path(cfg.root)
    try:
        agent, hooked = _builder_agent(cfg)
        instance = _instance_rules(cfg)
    except (OSError, ValueError) as exc:
        raise _refuse(d, f"the claude builder's agent or the instance's settings cannot be "
                         f"handed to it as the driver hands them ({json.dumps(str(exc))}); it "
                         "is never run without them, and was not started.") from exc
    guard = root / _BUILDER_GUARD
    agent_md = root / ".claude" / "agents" / f"{_BUILDER_AGENT}.md"
    if hooked and not guard.is_file():
        raise _refuse(d, f"{json.dumps(str(agent_md))} "
                         f"registers the guard hook ({_GUARD_COMMAND}), but "
                         f"{json.dumps(str(guard))} is missing, so the hook would block every "
                         "Bash call; it was not started. Restore the guard file, or render the "
                         "instance with ship_merge_guard = false.")
    if not os.path.lexists(guard):
        return _BuilderInputs(agent, hooked, instance, None)
    if not hooked:
        # The instance ships the guard, but the agent that would run it does not register it
        # (its `hooks:` block was edited out, lost in a `copier update` merge, or the guard
        # file outlived a re-render with ship_merge_guard = false). Claude Code runs a hook
        # only from where it is registered, and the claude family has no `gh` PATH shim in its
        # place (`native_guard`), so that builder would run with no STOP guard at all.
        raise _refuse(d, f"{json.dumps(str(guard))} is there, but {json.dumps(str(agent_md))} "
                         f"does not register it (the stock `hooks:` block, {_GUARD_COMMAND}), "
                         "so the claude builder would run with no STOP guard and the driver "
                         "seeds no hook its agent does not run; it was not started. Restore that "
                         "block in builder.md, or remove the guard file if the instance is "
                         "rendered with ship_merge_guard = false.")
    try:
        # Read whole, never best-effort (`_seed_sandbox_agents`): a link that leads nowhere
        # or a file the driver may not read refuses; the seed holds exactly these bytes.
        data = guard.read_bytes()
    except OSError as exc:
        raise _refuse(d, f"the guard hook {json.dumps(str(guard))} cannot be read "
                         f"({json.dumps(str(exc))}), so it could not be seeded for the claude "
                         "builder; it is never run without it, and was not started.") from exc
    return _BuilderInputs(agent, hooked, instance, data)


def _seed_builder_settings(cfg: Config, staging: Path, *, sandbox: bool, deny: list[str],
                           deny_write: list[Path], writable: list[Path],
                           instance: _InstanceRules) -> bytes:
    """Write the claude builder's settings (:data:`_BUILDER_SETTINGS`) into its cwd
    ``staging`` and return the bytes written; the launch hands them over with ``--settings``.
    Raises on any failure (:class:`_LeafNotSpawned`, ``OSError``): the builder never runs
    without them.

    The base is EXACTLY what a confined Check leaf gets (:func:`_seed_sandbox_settings`,
    ``confined``): the sandbox on and fail-closed (``enabled``, ``allowUnsandboxedCommands:
    false``, ``failIfUnavailable: true``), the ``[leaves.sandbox]`` exemptions and network
    grants the instance opted into, the credential deny (#935) and the operator's own denies
    (#936). On top, for the builder:

    * ``permissions.deny`` — ``deny`` (the bundle, the instance root, the bundle root, the
      output base but ``staging``, the seeded ``.claude/``, what git runs), then the
      instance's own ``deny`` rules; its ``ask`` rules as ``ask``;
    * ``permissions.allow`` — the read-only :data:`_READ_TOOLS`, which is what the builder's
      reads of its brief and the instance root rest on; no ``Edit`` or ``Write`` anywhere;
    * ``permissions.blockWritesOutsideWorkingDirectories`` — its file tools write nowhere but
      its working directories (its cwd and what ``--add-dir`` grants), whatever an allow says;
    * ``sandbox.filesystem`` — ``writable`` (the tree it edits and what of its git dirs a
      commit writes) as write roots beside its cwd, and ``deny_write`` again by exact path.

    With ``sandbox`` off (``[leaves.builder] sandbox = false``) the ``sandbox`` block goes and
    everything else stays."""
    _seed_sandbox_settings(cfg, staging, families.BUILTIN["claude"], confined=True)  # raises
    dest = staging / _BUILDER_SETTINGS
    policy = json.loads(dest.read_text(encoding="utf-8"))
    permissions = policy.setdefault("permissions", {})
    permissions["deny"] = list(dict.fromkeys([*deny, *permissions.get("deny", []),
                                              *instance.deny]))
    permissions["allow"] = list(dict.fromkeys([*permissions.get("allow", []), *_READ_TOOLS]))
    if instance.ask:
        permissions["ask"] = list(dict.fromkeys([*permissions.get("ask", []), *instance.ask]))
    permissions["blockWritesOutsideWorkingDirectories"] = True
    if sandbox:
        fs = policy["sandbox"].setdefault("filesystem", {})
        fs["allowWrite"] = list(dict.fromkeys(
            [*fs.get("allowWrite", []), *(str(s) for p in writable for s in _plain(p))]))
        fs["denyWrite"] = list(dict.fromkeys(
            [*fs.get("denyWrite", []), *(str(s) for p in deny_write for s in _plain(p))]))
    else:
        policy.pop("sandbox", None)
    data = (json.dumps(policy, indent=2) + "\n").encode("utf-8")
    dest.write_bytes(data)  # bytes as they are: what is read back is compared with them
    return data


def _seed_claude_builder(d: Path, cfg: Config, staging: Path, edit_root: Path,
                         links: _GitLinks | None, *, sandbox: bool) -> tuple[list[Path], _Seed]:
    """Seed a claude builder's cwd ``staging`` before launch and return what of its git dirs
    it writes outside the tree it edits (:func:`_git_denies`), which the launch grants beside
    that tree, and what was seeded (:func:`_seed_record`) — or :class:`DoRefused`, before an
    attempt is counted.

    What it seeds, from the instance's config as read now (:func:`_builder_inputs`, which the
    hold read too): the guard hook, where the instance ships one (no best-effort handling: one
    that cannot be read refuses); the agent in :data:`_BUILDER_AGENTS`; the settings
    (:func:`_seed_builder_settings`), with the instance's rules merged; and, under the sandbox,
    its tool cache. Each file is then read back, and must hold exactly the bytes written
    (:func:`_seed_record`) — as it must again right before each attempt is spawned, retries
    included (:func:`_seed_changed`, in :func:`_do_build_launch`). Refused: an output base
    that cannot be listed; what :func:`_builder_inputs` refuses; a seed that cannot be written
    or does not read back as written; and a tree, git path or output directory it must write
    that lies in a path its seed denies (a checkout inside the instance root): it could not
    do its work."""
    root = Path(cfg.root)
    try:
        base_rules, siblings = _output_base_denies(cfg, staging)
    except OSError as exc:
        raise _refuse(d, f"the Do output base {json.dumps(str(_output_base(cfg)))} cannot be "
                         f"listed, or its entries cannot be denied by name "
                         f"({json.dumps(str(exc))}): another Do's output directory there would "
                         "be left writable to the claude builder, and it was not started.") from exc
    try:
        gits, git_denied = _git_denies(links)
    except OSError as exc:
        raise _refuse(d, f"the git dir of the tree the claude builder edits cannot be listed "
                         f"({json.dumps(str(exc))}), so another lane's git dir there could not "
                         "be denied to it; it was not started.") from exc
    inputs = _builder_inputs(d, cfg)
    fixed = [("bundle", d), ("instance root", root), ("bundle root", Path(cfg.bundle_root)),
             *(("other Do output directory", p) for p in siblings)]
    for what, g in (("tree it edits", edit_root), ("output directory", staging),
                    *(("git path", g) for g in gits)):
        for label, protected in fixed:
            if _inside(g, protected):
                raise _refuse(d, f"the claude builder's {what} {json.dumps(str(g))} lies inside "
                                 f"the {label} {json.dumps(str(protected))}, which its seed "
                                 "denies, so it could not write there; it was not started. "
                                 "Move the target checkout (or the instance) so they do not "
                                 "nest, then re-run.")
    seed = staging / ".claude"
    denied = [d, root, Path(cfg.bundle_root), seed, *git_denied]
    deny = [rule for p in denied for rule in _edit_rules(p)] + base_rules
    outside = [g for g in gits if not _inside(g, edit_root)]  # a `.git` in the tree is in it
    wrote: dict[str, bytes] = {}                 # each file seeded, with the bytes written
    try:
        if inputs.guard is not None:
            (seed / "hooks").mkdir(parents=True, exist_ok=True)
            (staging / _BUILDER_GUARD).write_bytes(inputs.guard)
            wrote[_BUILDER_GUARD] = inputs.guard
        wrote[_BUILDER_SETTINGS] = _seed_builder_settings(
            cfg, staging, sandbox=sandbox, deny=deny, deny_write=[*denied, *siblings],
            writable=[edit_root, *outside], instance=inputs.instance)
        agents = (json.dumps({_BUILDER_AGENT: inputs.agent}, indent=2) + "\n").encode("utf-8")
        (staging / _BUILDER_AGENTS).write_bytes(agents)
        wrote[_BUILDER_AGENTS] = agents
        if sandbox:
            (staging / _TOOL_CACHE).mkdir()
    except (OSError, ValueError, _LeafNotSpawned) as exc:
        raise _refuse(d, f"could not write the claude builder's seed into "
                         f"{json.dumps(str(seed))} ({json.dumps(str(exc))}); it is never run "
                         "without it, and was not started.") from exc
    try:
        # Read back before launch: what the driver cannot verify it never hands over. Under
        # `-p` Claude Code ignores, without a word, a settings file it cannot load, and the
        # builder would run with no sandbox and none of the denies. The record is also what
        # alone counts as the driver's once the builder stops (`_builder_left`).
        seeded = _seed_record(staging, wrote, frozenset({_TOOL_CACHE} if sandbox else ()))
    except OSError as exc:
        raise _refuse(d, f"the claude builder's seed in {json.dumps(str(seed))} does not read "
                         f"back as the driver wrote it ({json.dumps(str(exc))}); it is never "
                         "run on a seed the driver could not verify, and was not started.") from exc
    return outside, seeded


def _builder_launch(d: Path, cfg: Config, builder: LeafConfig,
                    profile: families.FamilyProfile, staging: Path, edit_root: Path,
                    links: _GitLinks | None, env: dict) -> _Launch:
    """Where and how this Do's builder runs (#1054), or :class:`DoRefused` before launch;
    ``env`` gets what the launch adds.

    * claude: in its output directory ``staging``, seeded (:func:`_seed_claude_builder`),
      granted the tree it edits and what a commit writes of its git dirs (``--add-dir``: the
      places its sandbox writes, :func:`_git_denies`), and handed its seed by flags alone —
      every setting source and every MCP server off (:data:`_BUILDER_SCOPE_ARGV`), the seeded
      settings (``--settings``) and its agent (``--agents``) — so Claude Code loads nothing
      from a ``.claude/`` of any directory, trusted or not — and run as that agent
      (``--agent builder``, added where neither its argv nor its ``agent`` key names one, so
      the guard hook on it runs for the builder's own calls). It spawns on the BUILT-IN claude
      profile, so no ``[families.claude]`` key adds argv the screen never read (as for a
      Check leaf, #936). Under its sandbox its tool cache is this Do's own
      (``XDG_CACHE_HOME``, ``PRE_COMMIT_HOME``). With ``[leaves.builder] sandbox = false`` it
      keeps all of that but the sandbox and the cache, and runs unconfined.
    * another ``cwd_discovery`` family (one of its own, or codex or gemini set so too): in its
      output directory, never the instance root, granted the tree it edits; no seed, and
      unconfined, which its one line says with its family's name. A STOP hook of its own
      (``native_guard``) is not found from there: it gets the ``gh`` PATH shim in its place
      (:func:`_guard_left_behind`), and its line says that too.
    * codex: in the tree it edits (#136, #1029), granted its output directory and what a
      commit writes of the tree's git dirs, never the bundle (#1031, :func:`_codex_launch`);
      the temp roots are taken out of its sandbox, its ``TMPDIR`` is made in its output
      directory (``env``), and the argv it is spawned with is read for its confinement.
    * gemini: in the tree it edits (#136, #1029), granted its bundle and its output directory
      (#230); the argv it is spawned with is read for its sandbox switch, and under one that
      switches it on, ``env`` holds that sandbox on (#1098, :func:`_gemini_launch`), and the
      argv is read for a directory it grants beyond those two (#1099).
    * any other family: in the tree it edits (#136, #1029), as before; one with a grounding
      flag is granted its output directory beside the bundle (#230)."""
    if _claude_builder(profile):
        sandboxed = _builder_sandboxed(cfg, profile)
        gits, seeded = _seed_claude_builder(d, cfg, staging, edit_root, links,
                                            sandbox=sandboxed)
        spawn = families.BUILTIN["claude"]
        flag = spawn.grounding_flag
        extra = [w for p in dict.fromkeys([edit_root, *gits]) for w in (flag, str(p))]
        extra += [*_BUILDER_SCOPE_ARGV, "--settings", str(staging / _BUILDER_SETTINGS),
                  "--agents", str(staging / _BUILDER_AGENTS)]
        # …and it runs AS that agent. Claude Code runs an agent `--agents` hands it as the
        # session only when `--agent` names it; otherwise the agent is a subagent the session
        # may never call, and the guard hook on it never runs for the builder's own Bash. Its
        # `agent` key adds `--agent` (:func:`_role_injection`), and the screen lets that key and
        # its argv name only `builder`; where neither names one, the driver does.
        if not (str(builder.agent or "")
                or _option_values([str(w) for w in builder.argv], "--agent")):
            extra += ["--agent", _BUILDER_AGENT]
        key = (builder.family or "").strip().lower()
        ignored = [k for k in (cfg.families.get(key) or {}) if k in vars(spawn) and k != "name"]
        if ignored:
            print(f"leaves: [families.{key}] {', '.join(ignored)} ignored for the Do builder: "
                  "the driver hands it its seed, so it spawns on the built-in claude profile "
                  "(#1054)", file=sys.stderr)
        if not sandboxed:
            return _Launch(staging, extra, "the claude builder's seeded sandbox is off: "
                                           "[leaves.builder] sandbox = false", spawn, seeded)
        cache = staging / _TOOL_CACHE
        env["XDG_CACHE_HOME"] = str(cache)
        env["PRE_COMMIT_HOME"] = str(cache / "pre-commit")
        return _Launch(staging, extra, "", spawn, seeded)
    unconfined = _unconfined_why(profile)
    if unconfined and _names_claude_code(builder.argv):
        unconfined += ("; its argv runs Claude Code: set `family = \"claude\"` to run it under "
                       "the seed the driver hands a claude builder")
    flag = profile.grounding_flag
    if profile.cwd_discovery:
        # Any other family that finds its config from its cwd runs from its output directory,
        # never the instance root (#136, #1029), and is granted the tree it edits; the harness
        # seeds it nothing there, so it runs unconfined, as its one line says. A STOP hook of
        # its own stays behind with the instance root: the `gh` PATH shim stands in for it
        # (`_guard_left_behind`, `_do_build_launch`), and the same line says so.
        unconfined = unconfined or (
            f"the '{profile.name}' family is set to `cwd_discovery = true`, so it runs from its "
            "Do output directory, where the harness confines nothing: only a claude builder "
            "gets the seed the driver writes there")
        if _guard_left_behind(profile):
            unconfined += ("; the STOP hook of its own (`native_guard = true`) that it found "
                           "from the instance root is not found from there, so it gets the "
                           "driver's `gh` PATH shim in that hook's place")
        return _Launch(staging, [flag, str(edit_root)] if flag else [], unconfined, None)
    if profile.name == "codex":
        return _codex_launch(d, cfg, builder, profile, staging, edit_root, links, env)
    if profile.name == "gemini":
        return _gemini_launch(d, cfg, builder, profile, staging, edit_root, env)
    # Other command builders (a local agentic CLI) have no cwd-walking agent machinery, so
    # they are confined by running *in* the tree they edit (cwd): the worktree, or with no
    # worktree the target checkout — never the harness root, where nothing stops them writing
    # a bundle (#136, #1029). A sandboxing family can only write cwd + roots granted with its
    # grounding flag, so the bundle dir, where brief.md is, stays an extra root (#230) beside
    # the output directory; a family with no grounding flag (generic) is unsandboxed and
    # reaches both anyway. A codex builder no longer gets the bundle (#1031, above); a gemini
    # builder keeps it (#1098, above).
    return _Launch(edit_root, [flag, str(d), flag, str(staging)] if flag else [], unconfined,
                   None)


#: Whether Do's builder asks :func:`_invoke` for its live tool-use stream: what its launch
#: passes (:func:`_do_build_launch`) and what the codex screen composes, from one value (#1031).
_BUILDER_STREAM = True
#: The builder's ``TMPDIR`` under its output directory (#1031): no Do-owned name, so copy-in
#: never takes it, made afresh before each retry or the retry is not spawned
#: (:func:`_fresh_builder_tmp`), and removed once the builder stops (:func:`_drop_builder_tmp`).
_BUILDER_TMP = "tmp"


def _codex_launch(d: Path, cfg: Config, builder: LeafConfig,
                  profile: families.FamilyProfile, staging: Path, edit_root: Path,
                  links: _GitLinks | None, env: dict) -> _Launch:
    """How a codex Do builder runs (#1031): in the tree it edits (#136, #1029), granted
    (``--add-dir``) its output directory ``staging`` and what a commit writes of the tree's git
    dirs (:func:`_git_writes`) — never the bundle: under ``workspace-write`` codex reads
    everywhere and writes only cwd and those roots, so it still reads its brief. The temp
    roots are taken out of its sandbox (``temp_roots_off_argv``) and its ``TMPDIR`` is
    ``<staging>/tmp``, made here. Whether it runs confined is read from the argv it is
    spawned with, composed by the one composition :func:`_invoke` spawns (:func:`_spawn_argv`)
    from what the launch hands it — this ``extra`` argv, :data:`_BUILDER_STREAM` and this
    ``profile``, which it spawns on (:func:`_codex_unconfined`)."""
    flag = profile.grounding_flag
    grants = [staging, *(g for g in _git_writes(links) if not _inside(g, edit_root))]
    extra = [w for p in dict.fromkeys(grants) for w in (flag, str(p))] if flag else []
    extra += profile.temp_roots_off_argv
    tmp = staging / _BUILDER_TMP
    tmp.mkdir()
    env["TMPDIR"] = str(tmp)
    spawned = _spawn_argv(cfg, builder, profile, extra_argv=extra, stream_json=_BUILDER_STREAM)
    return _Launch(edit_root, extra, _codex_unconfined(d, cfg, spawned, staging, edit_root),
                   profile, tmp=tmp)


def _drop_builder_tmp(tmp: Path) -> None:
    """Remove the builder's ``TMPDIR`` once it has stopped (#1031), never following a link the
    builder left in its place. Never raises: what is left over keeps the output directory for
    the report, as anything the builder left there does."""
    with contextlib.suppress(Exception):
        if os.path.islink(tmp) or not os.path.isdir(tmp):
            if os.path.lexists(tmp):
                os.unlink(tmp)
            return
        shutil.rmtree(tmp)


def _fresh_builder_tmp(tmp: Path) -> str:
    """Make the codex builder's ``TMPDIR`` afresh for a retry (#1031): ``""`` once the one the
    attempt before had is gone (:func:`_drop_builder_tmp`) and the directory made in its place
    reads back as a directory, no link, with nothing in it; else why not. The attempt before
    may have left files there, replaced it or removed it, and ``TMPDIR`` still names it. What
    the driver cannot remove is never handed on: a retry would take that attempt's scratch for
    its own, so it is not spawned (``prompt_for``). Never raises."""
    _drop_builder_tmp(tmp)
    where = json.dumps(str(tmp))
    try:
        if os.path.lexists(tmp):
            if not stat.S_ISDIR(os.lstat(tmp).st_mode):
                return f"{where} could not be removed, and is no directory"
            return (f"{where} could not be removed: it still holds "
                    f"{json.dumps(sorted(os.listdir(tmp))[:5])}")
        tmp.mkdir()  # no `exist_ok`: what stands there now is not the driver's
        if not stat.S_ISDIR(os.lstat(tmp).st_mode) or os.listdir(tmp):
            return f"{where} does not read back as the empty directory the driver made"
    except OSError as exc:
        return f"{where} could not be made afresh ({json.dumps(str(exc))})"
    return ""


def _codex_unconfined(d: Path, cfg: Config, spawned: list[str], staging: Path,
                      edit_root: Path) -> str:
    """Why the codex builder runs unconfined, or ``""`` (#1031), read from ``spawned``: the
    argv :func:`_invoke` spawns it with (:func:`_spawn_argv`) — its argv and role argv, the
    ``model`` / ``effort`` mapping, the driver's grants and temp-root flags, then the stream
    flags when it runs headless or its seed separator when it is interactive, any of them from
    a ``[families.codex]`` override — by :func:`families.codex_argv_unconfined`. A directory it
    hands ``--add-dir`` / ``-C`` / ``--cd`` (``~`` expanded), when relative, is read against
    the cwd and against every working root a ``-C`` / ``--cd`` gives: it widens the sandbox
    when it covers the instance root, the bundle root or this bundle, or lies inside one, or
    does so for the Do output base anywhere but inside this Do's own output directory — the
    driver's own grants read as any other. The reason names the family, as the "ran
    unconfined" line must."""
    why = [families.codex_argv_unconfined(spawned)]
    given = [(o, os.path.expanduser(v)) for o, v in families.codex_dirs(spawned)]
    bases = [edit_root, *(edit_root / v for o, v in given if o == "--cd")]
    fixed = [("instance root", Path(cfg.root)), ("bundle root", Path(cfg.bundle_root)),
             ("bundle", d)]
    base = _output_base(cfg)
    for option, value in given:
        for p in ([Path(value)] if os.path.isabs(value) else [b / value for b in bases]):
            hit = [f"the {label} {json.dumps(str(q))}" for label, q in fixed
                   if _inside(p, q) or _inside(q, p)]
            if not _inside(p, staging) and (_inside(p, base) or _inside(base, p)):
                hit.append(f"the Do output base {json.dumps(str(base))} beyond this Do's own "
                           "output directory")
            if hit:
                why.append(f"grants `{option} {value}`, which reaches {', '.join(hit)}")
                break
    found = "; ".join(w for w in why if w)
    return f"the codex builder's argv {found}" if found else ""


def _gemini_launch(d: Path, cfg: Config, builder: LeafConfig,
                   profile: families.FamilyProfile, staging: Path, edit_root: Path,
                   env: dict) -> _Launch:
    """How a gemini Do builder runs (#1098): in the tree it edits (#136, #1029), granted
    (``--include-directories``) its bundle, where its brief is, and its output directory
    ``staging`` (#230). Whether it starts its sandbox is read from the argv it is spawned with,
    composed by the one composition :func:`_invoke` spawns (:func:`_spawn_argv`) from this
    ``extra`` argv, :data:`_BUILDER_STREAM` and this ``profile``, which it spawns on, as
    gemini-cli's own two parses read it (:func:`families.gemini_argv_unconfined`). One that does
    not switch it on, that switches it off last, that runs a command of gemini-cli's own (a
    subcommand, ``--isCommand``), or that the driver cannot read, launches with ``env`` as it
    is, so an operator's ``--no-sandbox`` stands, and the Do says it ran unconfined. One that
    switches it on launches with the sandbox held on in its environment
    (:func:`_gemini_sandbox_env`), which gemini-cli v0.73.0 reads over its argv: a non-empty
    ``SANDBOX`` starts no sandbox at all (packages/cli/src/gemini.tsx,
    packages/cli/src/config/sandboxConfig.ts), and ``GEMINI_SANDBOX`` overrides ``-s`` in a
    gemini-cli that does not set it itself (packages/cli/src/config/config.ts:680-682). Under
    that sandbox, a directory the argv grants beyond the bundle and ``staging`` widens it, and
    the Do says it ran unconfined (#1099, :func:`_gemini_widened`). The sandbox is held on all
    the same."""
    flag = profile.grounding_flag
    extra = [flag, str(d), flag, str(staging)] if flag else []
    spawned, own = _spawn_argv_at(cfg, builder, profile, extra_argv=extra,
                                  stream_json=_BUILDER_STREAM)
    why = families.gemini_argv_unconfined(spawned)
    if why:
        return _Launch(edit_root, extra, f"the gemini builder's argv {why}", profile)
    wide = _gemini_widened(d, spawned, own, staging, edit_root, env)
    return _Launch(edit_root, extra, f"the gemini builder's argv {wide}" if wide else "",
                   profile, drop_env=_gemini_sandbox_env(env))


def _windows_like(effective: dict) -> bool:
    """Whether the environment ``effective`` a builder starts with is a Windows-like host's, as
    :func:`_publisher_gits` knows one: ``os.name`` is ``"nt"``, or it carries a ``PATHEXT``
    (Windows always sets one, and a Cygwin or MSYS2 Python, which calls itself POSIX but
    launches a Windows binary, keeps it)."""
    return os.name == "nt" or bool(effective.get("PATHEXT"))


def _gemini_widened(d: Path, spawned: list[str], own: range, staging: Path,
                    edit_root: Path, env: dict) -> str:
    """What the gemini builder's argv ``spawned`` grants it beyond this Do (#1099), or ``""``.

    Each ``--include-directories`` element is read as gemini-cli v0.73.0 reads it
    (:func:`families.gemini_include_dirs`). ``own`` is where the driver's own grants stand in
    ``spawned``: a value only those words give never counts, and a value any other word gives
    counts, even one that names the bundle as they do. Each element is expanded by
    ``resolvePath`` (:func:`families.gemini_resolve_path`) against gemini-cli's home directory:
    ``GEMINI_CLI_HOME`` when the environment it starts with sets one, else ``$HOME``, as Node's
    ``os.homedir`` reads it (``homedir``, packages/core/src/utils/paths.ts:22-28). A relative
    one is resolved against its cwd ``edit_root`` (``path.resolve(this.targetDir,
    directory)``, packages/core/src/utils/workspaceContext.ts:137-150). Each is then taken at
    its real path, as its workspace takes it. It is this Do's only when it is the bundle ``d``
    or ``staging``, or lies inside one (their real paths). Anything else, an ancestor of
    either included, widens the sandbox.

    What the driver cannot place counts against confinement:

    * a value that is no string, or one that starts with ``-``;
    * any value on a Windows-like host (:func:`_windows_like`). gemini-cli resolves it by
      Windows rules there (a ``~\\`` prefix, drives, a rooted path with no drive), which have
      no run behind them here;
    * a relative one where ``--worktree`` moves gemini-cli's cwd;
    * one whose path holds a ``%``, as gemini-cli URI-decodes the path before it takes the
      real path (``resolveToRealPath``, paths.ts:502-518)."""
    effective = {**os.environ, **env}
    windows = _windows_like(effective)
    home = effective.get("GEMINI_CLI_HOME") or (
        effective["HOME"] if "HOME" in effective else os.path.expanduser("~"))
    given, moved = families.gemini_include_dirs(spawned, own)
    grants = [Path(os.path.realpath(p)) for p in (d, staging)]
    cwd = os.path.realpath(edit_root)
    why: list[str] = []
    for said, value in given:
        shown = f"`{families.gemini_shown(said)}`"
        if value is None:
            why.append(f"carries {shown}, which the driver cannot read as a directory")
            continue
        if value.startswith("-"):
            why.append(f"grants {shown}, whose `{families.gemini_shown(value)}` starts with "
                       "`-`, which the driver does not place")
            continue
        if windows:
            why.append(f"grants {shown}, which gemini-cli resolves by Windows rules on this "
                       "Windows-like host, where the driver places no value")
            continue
        path = families.gemini_resolve_path(value, home)
        if not os.path.isabs(path):
            if moved:
                why.append(f"grants {shown}, which is relative, and "
                           f"`{families.gemini_shown(moved)}` moves gemini-cli's cwd, so the "
                           "driver does not place it")
                continue
            path = os.path.normpath(os.path.join(cwd, path))
        if "%" in path:
            why.append(f"grants {shown}, whose path {json.dumps(path)} holds a `%`, which "
                       "gemini-cli URI-decodes before it takes the real path, so the driver "
                       "does not place it")
            continue
        try:
            real = Path(os.path.realpath(path))
        except (OSError, ValueError):
            why.append(f"grants {shown}, whose real path the driver cannot read")
            continue
        if not any(real == g or real.is_relative_to(g) for g in grants):
            why.append(f"grants {shown}, which reaches {json.dumps(str(real))}, beyond this "
                       "Do's bundle and output directory")
    return "; ".join(dict.fromkeys(why))


def _gemini_sandbox_env(env: dict) -> tuple[str, ...]:
    """Hold a gemini builder's sandbox on in the environment it starts with (#1098), for an argv
    that switches it on: ``env``, the launch's overlay, is changed, and what the builder must
    not inherit is returned (its ``drop_env``).

    * ``SANDBOX`` is held present and empty. gemini-cli reads it only for truth, so an empty one
      starts the sandbox; and a ``.env`` that gemini-cli loads (the lane's, an ancestor's,
      ``$HOME``'s) sets a key only where the environment lacks it (``if
      (!Object.hasOwn(process.env, key))``, packages/cli/src/config/settings.ts:789), so none
      can set it. A dropped one would be filled from a ``.env``.
    * ``GEMINI_SANDBOX`` is kept when every value the builder would get switches the sandbox on
      as gemini-cli reads it (:func:`families.gemini_sandbox_env_on`: ``docker`` and the other
      backends, ``true``, ``1``). Otherwise it is held present, so no ``.env`` sets it either,
      with the first of those values that does, or else ``true``.

    Where the builder's environment reads a name in any case, each key is every name that
    folds to it. That is a Windows-like host, known as :func:`_publisher_gits` knows it: the
    environment carries a ``PATHEXT`` (Windows always sets one, and a Cygwin or MSYS2 Python,
    which calls itself POSIX but launches a Windows binary, keeps it), or ``os.name`` is
    ``"nt"``. There a key held is held once, in capitals: a name for it in another case is
    taken out of ``env`` and dropped. A ``GEMINI_SANDBOX`` kept keeps every spelling it has,
    each of which switches the sandbox on. Elsewhere a name in another case is another
    variable, which gemini-cli does not read, and it is left alone. The tests drive the Windows
    reading on a POSIX host by a Windows ``PATHEXT``; the ``os.name == "nt"`` branch has no
    native Windows run behind it."""
    effective = {**os.environ, **env}
    any_case = _windows_like(effective)
    drop: list[str] = []

    def held(key: str) -> list[str]:
        return [k for k in effective
                if (k.casefold() == key.casefold() if any_case else k == key)]

    def only(key: str, value: str) -> None:
        for k in held(key):
            if k != key:
                env.pop(k, None)
                if k in os.environ:
                    drop.append(k)
        env[key] = value

    only("SANDBOX", "")
    switch = held("GEMINI_SANDBOX")
    on = [effective[k] for k in switch if families.gemini_sandbox_env_on(effective[k])]
    if not switch or len(on) < len(switch):
        only("GEMINI_SANDBOX", on[0] if on else "true")
    return tuple(drop)


# ----------------------------------------------------------------------------
# Every other bundle, for a Do whose builder ran unconfined (#1038). The checks on the bundle
# being built (#920, #976) look at no other, and #977 keeps only a CONFINED builder out of
# the rest of the bundle root. An unconfined one (`_Launch.unconfined`) writes there with the
# operator's own rights: a forged set planted in another bundle reads COMPLETE there, and
# that bundle is never built again. So, for such a Do only, what stands under the bundle
# root outside this Do's bundle is recorded just before launch (identities, never contents;
# a link with what it leads to) and compared once the builder stops and before each retry,
# each walk held to one tree. Whatever differs is named, one line per bundle, and refuses
# this Do. Nothing is written, undone or made again there: the change may be a person's or
# another run's, a false positive the design accepts, so what is named is checked by hand.
# ----------------------------------------------------------------------------
#: Where an archived bundle lies under the bundle root (`Config.find_bundle`).
_ARCHIVE_DIR = "completed"
#: How many changed paths under one bundle its line names; the rest are counted.
_SIBLING_PATHS_SHOWN = 5
#: How to keep other runs from writing the bundle root while an unconfined builder runs. A
#: run's lane count is `[driver].lanes`, and `PDCA_LANES` and `--lanes` override it
#: (`config.py`, `cli.py`), so following the advice means all three.
_SERIALLY = ("run unconfined builders serially (`[driver].lanes = 1`, and no `PDCA_LANES` "
             "or `--lanes` above 1, which override it)")
#: What every line naming another bundle ends with.
_SIBLINGS_SERIAL = ("A run that writes another bundle while an unconfined builder runs (a "
                    "sign-off in another shell, another lane of a flow) refuses that Do the "
                    f"same way: {_SERIALLY}.")
#: Added to the identity of a directory under the bundle root that is closed to this user
#: (:func:`_closed`): it is compared by that identity alone, as nothing under it is read.
_CLOSED = "closed"
#: What a symbolic link under the bundle root leads to when nothing stands there
#: (:func:`_led_to`).
_DANGLING = "dangling"
#: How many times the launch record is taken before a bundle root that changes each time it
#: is read refuses the Do (:func:`_sibling_record`).
_SIBLING_TRIES = 3


class _Siblings(NamedTuple):
    """What stood under the bundle root outside this Do's own bundle when its unconfined
    builder launched (:func:`_sibling_record`, #1038)."""
    root: Path               # the bundle root as configured, made absolute, its `..` kept
    own: str                 # this Do's bundle, by its path under root
    chain: dict[Path, tuple]  # each step of the way to root (:func:`_dir_id`, #1089)
    ids: dict[str, tuple]    # each entry under root but own (:func:`_sibling_walk`)


class _Unwalked(Exception):
    """What stopped a walk of the bundle root part-way (:func:`_sibling_walk`, #1038): ``at``,
    the path that could not be read whole, and ``why``."""

    def __init__(self, at: Path, why: str) -> None:
        super().__init__(f"{at} {why}")
        self.at, self.why = at, why


class _Raced(_Unwalked):
    """A walk of the bundle root (:func:`_sibling_walk`, #1038) cut short because what it read
    changed under it: a directory that went, was replaced or changed while it was walked, an
    entry listed and then gone, a step of the way to the root that moved. What was read may
    not be one tree. The launch record is taken again (:func:`_sibling_record`); once the
    builder stops, it is a change like any other, and the root is named as not checked."""


def _closed(p: Path) -> bool:
    """Whether directory ``p`` under the bundle root is closed to this user (#1038): the kernel
    refuses to look a name up in it (``..``, so nothing in it is read), and its mode gives
    this user no search, by the owner's, group's or others' bits as they apply. Then a
    builder running as this user reaches and changes nothing in it without that mode changing
    first, and that changes its status-change time, so it is compared by its own identity.
    A refusal its mode does not explain (an access list, a security module) is not that:
    what is in it may still be open to the builder, so :class:`_Unwalked` is raised. Raises
    ``OSError`` on any error but a refusal."""
    try:
        os.lstat(os.path.join(p, os.pardir))
        return False
    except PermissionError as exc:
        refused = exc
    geteuid = getattr(os, "geteuid", None)
    st = os.lstat(p)
    bit = (0 if geteuid is None else  # no POSIX owner to tell the bits by
           stat.S_IXUSR if st.st_uid == geteuid() else
           stat.S_IXGRP if st.st_gid == os.getegid() or st.st_gid in os.getgroups() else
           stat.S_IXOTH)
    if not bit or st.st_mode & bit:
        raise _Unwalked(p, f"could not be searched ({refused}), though its mode does not "
                           "say so")
    return True


def _led_to(p: Path, got: tuple) -> tuple | str:
    """What the symbolic link ``p`` under the bundle root, read as ``got``, leads to (#1038):
    the identity of the file the kernel reaches through it (as :func:`_lstat_id` gives it,
    ``ctime`` included), or :data:`_DANGLING` when nothing stands there. A bundle's files are
    read through a link, so a file written through one changes the bundle's state and nothing
    the link's own ``lstat`` shows: both are recorded. No content is read, and nothing past the
    link is walked. Raises :class:`_Raced` when the link went or changed while it was read, and
    :class:`_Unwalked` when where it leads cannot be read (a step with no search, a loop): what
    stands there could change unseen."""
    try:
        st = os.stat(p)
        to: tuple | str = (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns,
                           st.st_ctime_ns)
        err: OSError | None = None
    except (FileNotFoundError, NotADirectoryError):
        to, err = _DANGLING, None
    except OSError as exc:
        to, err = _DANGLING, exc
    try:
        again = _lstat_id(p, ctime=True, strict=True)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _Raced(p, f"went while it was walked ({exc})") from exc
    except OSError as exc:
        raise _Unwalked(p, f"could not be read again ({exc})") from exc
    if again != got:
        raise _Raced(p, "changed while it was walked")
    if err is not None:
        raise _Unwalked(p, f"is a symbolic link to what could not be read ({err}): what stands "
                           "there could change unseen") from err
    return to


def _leads_to_dir(got: tuple) -> bool:
    """Whether an identity :func:`_sibling_walk` recorded is a symbolic link to a directory."""
    return stat.S_ISLNK(got[2]) and isinstance(got[-1], tuple) and stat.S_ISDIR(got[-1][2])


def _sibling_walk(root: Path, own: str | None) -> dict[str, tuple] | None:
    """Every entry under ``root`` but ``own`` and what lies under it, by its ``/``-joined path
    under ``root``, with its identity (:func:`_lstat_id`, ``ctime`` included): read by
    ``lstat``, no link followed, no content read, no depth that stops it. A symbolic link also
    has what it leads to (:func:`_led_to`), which is never walked. None when nothing stands at
    ``root`` (it, or a directory on the way to it, is not there). ``root`` itself is listed as
    configured, through a link it may be.

    The walk is held to the tree it reads, so what it returns was one tree, each directory
    with what was in it. When the walk looks into a directory, it must still be the one found
    there (device and inode, still a directory), and once what is in it has been read it must
    read exactly as it did then; that is the identity recorded for it. Otherwise it went, was
    replaced or changed while it was walked, and :class:`_Raced` is raised. So it is for an
    entry listed and then gone, and for any error that such a change explains: a directory is
    never taken for gone, nor a listing for all of it, on an error alone. Once the walk has
    read it all, the root and every entry are read again and must read as the walk found them:
    a change made before the walk ended in a part it had already read (a note made in a
    directory listed before, a file there rewritten in place) is :class:`_Raced` too. So what
    is returned is the tree as it stood when the walk ended, not a tree gone stale by then.

    A directory closed to this user (:func:`_closed`) is recorded by its own identity and
    :data:`_CLOSED`, with nothing under it. Anything else the walk cannot read whole, while
    what it read stands still, raises :class:`_Unwalked`, never read as "not there" nor as "as
    before": ``root`` itself that cannot be read or listed, a directory that can be searched
    but not listed (what is in it can be changed by name, unseen), a listing that stops
    part-way, an entry that cannot be read, a link that leads where nothing can be read."""
    def read(p: Path, rel: str) -> tuple:  # the root followed as configured, nothing else
        if rel:
            return _lstat_id(p, ctime=True, strict=True)
        st = os.stat(p)
        return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def held(p: Path, rel: str, pre: tuple, when: str = "while it was walked") -> tuple:
        try:  # p read again: as pre, or raced
            now = read(p, rel)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise _Raced(p, f"went {when} ({exc})") from exc
        except OSError as exc:
            raise _Unwalked(p, f"could not be read again ({exc})") from exc
        if now != pre:
            raise _Raced(p, f"changed {when}")
        return now

    try:
        top = read(root, "")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise _Unwalked(root, f"could not be read ({exc})") from exc
    if not stat.S_ISDIR(top[2]):
        raise _Unwalked(root, "is not a directory")
    ids: dict[str, tuple] = {}
    stack: list[tuple[str, tuple]] = [("", top)]  # each directory, with how it was found
    while stack:
        rel, found = stack.pop()
        here = root / rel if rel else root
        try:
            pre = read(here, rel) if rel else found
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise _Raced(here, f"went while it was walked ({exc})") from exc
        except OSError as exc:
            raise _Unwalked(here, f"could not be read ({exc})") from exc
        if pre[:2] != found[:2] or not stat.S_ISDIR(pre[2]):
            raise _Raced(here, "was replaced while it was walked")
        # Each error below is first held against `pre`: one that a change made meanwhile
        # explains (a listing cut short as its directory went) is that change, never this.
        try:
            closed = bool(rel) and _closed(here)
        except _Unwalked:  # refused, though its mode does not say so
            held(here, rel, pre)
            raise
        except OSError as exc:
            held(here, rel, pre)
            raise _Unwalked(here, f"could not be searched ({exc})") from exc
        names: list[str] = []
        if not closed:
            try:
                with os.scandir(here) as listing:
                    names = [e.name for e in listing]
            except OSError as exc:
                held(here, rel, pre)
                raise _Unwalked(here, (
                    f"can be searched but not listed ({exc}): what is in it can be changed by "
                    "its name unseen, so make it listable (`chmod u+r`)" if rel else
                    f"could not be listed ({exc})") if isinstance(exc, PermissionError) else
                    f"could not be listed whole ({exc})") from exc
        dirs: list[tuple[str, tuple]] = []
        for name in names:
            sub = f"{rel}/{name}" if rel else name
            if sub == own:
                continue
            p = root / sub
            try:
                got = _lstat_id(p, ctime=True, strict=True)
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise _Raced(p, f"was listed, then went ({exc})") from exc
            except OSError as exc:
                held(here, rel, pre)
                raise _Unwalked(p, f"could not be read ({exc})") from exc
            if stat.S_ISLNK(got[2]):
                got = (*got, _led_to(p, got))
            elif stat.S_ISDIR(got[2]):
                dirs.append((sub, got))
            ids[sub] = got
        post = held(here, rel, pre)
        if rel:
            ids[rel] = (*post, _CLOSED) if closed else post
        stack.extend(dirs)
    # Each directory was held only while it was walked, so a change made later in one already
    # read would leave what was read stale before the walk ended. Read again now, the root
    # and every entry must read as the walk found them. Each then stood so from its first
    # read until after the walk ended, and what is returned is the tree as it stood then.
    again = "while the bundle root was walked, after the walk had read it"
    held(root, "", top, again)
    for rel, got in ids.items():  # its identity as `read` gives it, then a link's `_led_to`
        p = root / rel            # or `_CLOSED`, which `held` does not read
        now = held(p, rel, got[:len(top)], again)
        if stat.S_ISLNK(now[2]) and _led_to(p, now) != got[-1]:
            raise _Raced(p, f"is a symbolic link to what changed {again}")
    return ids


def _sibling_record(d: Path, cfg: Config) -> _Siblings:
    """Record, just before an unconfined builder launches, what stands under the bundle root
    outside bundle ``d`` (:func:`_sibling_walk`) and each step of the way to the root
    (:func:`_dir_id`, #1089), for :func:`_siblings_changed` once the builder stops.

    The record is one tree, held as the check once the builder stops is held: a try that
    something else changed while it read (:class:`_Raced`: another run's write, a sibling
    archived, a step of the way to the root moved) is taken again, up to
    :data:`_SIBLING_TRIES` times, so a write made before the builder launched is never laid
    at its door. A root that changes on every try refuses the Do.

    :class:`DoRefused` is raised, the builder not started, when there would be nothing, or not
    that tree, to compare with: nothing stands at the root, ``d`` does not lie under it, a step
    of the way to it cannot be read, the walk could not read it all (:class:`_Unwalked`, any
    other error), or a symbolic link to a directory stands under it. Nothing past a link is
    walked (Design §2, 1089's rule), so what the builder writes there could not be shown
    unchanged; the directory itself belongs there."""
    root = Path(cfg.bundle_root).absolute()
    tries = 0
    try:
        while True:
            tries += 1
            try:
                rec = _sibling_take(root, d)
                break
            except _Raced:
                if tries >= _SIBLING_TRIES:
                    raise
        linked = sorted(rel for rel, got in rec.ids.items() if _leads_to_dir(got))
        if linked:
            more = f" (and {len(linked) - 1} more)" if len(linked) > 1 else ""
            raise _Unwalked(root / linked[0], f"is a symbolic link to a directory{more}, and no "
                                              "link is followed: nothing under it was recorded, "
                                              "so what the builder writes there could not be "
                                              "shown unchanged. Put the directory itself there "
                                              "(a bind mount keeps it where it lies)")
    except Exception as exc:  # noqa: BLE001 — what cannot be recorded refuses Do
        at, why = ((exc.at, exc.why) if isinstance(exc, _Unwalked) else
                   (root, f"could not be walked ({exc!r})"))
        fix = (f"It changed on each of {tries} tries, so something else writes there: "
               f"{_SERIALLY}, then re-run." if isinstance(exc, _Raced) else
               "Fix what the error names, then re-run.")
        raise _refuse(d, f"the bundle root {json.dumps(str(root))} could not be recorded for "
                         f"this unconfined builder: {json.dumps(str(at))} {why}. What the "
                         "builder changes in the other bundles there could not be checked once "
                         f"it stops, so it was not started. {fix}") from exc
    return rec


def _sibling_take(root: Path, d: Path) -> _Siblings:
    """One try at :func:`_sibling_record`'s record of what stands under the bundle ``root``
    outside bundle ``d``. The root is the path as configured, made absolute with its ``..``
    kept: the kernel takes a ``..`` after a link to the link's target's parent, and that is
    where the harness reads its bundles, while ``..`` dropped as text names another directory,
    or none. ``d`` is found under it by both real paths, so the bundle left out is the one the
    builder was handed, however either is spelled. Each step of the way to the root is read
    before the walk and must read the same once it is done. Raises :class:`_Raced` when it
    did not, or the walk raced; :class:`_Unwalked` when nothing stands at the root, ``d`` does
    not lie under it, or what is there could not be read."""
    top, real = Path(os.path.realpath(root)), Path(os.path.realpath(d))
    own = (real.relative_to(top).as_posix()
           if real != top and real.is_relative_to(top) else None)
    chain = {step: _dir_id(step) for step in _steps(root)}
    ids = _sibling_walk(root, own)
    if ids is None:
        raise _Unwalked(root, "does not stand: it, or a directory on the way to it, is not "
                              "there. Set the bundle root (`[paths].bundle_root`, "
                              "`PDCA_BUNDLE_ROOT`) to where the bundles lie")
    if own is None:
        raise _Unwalked(d, f"(really {json.dumps(str(real))}) does not lie under it (really "
                           f"{json.dumps(str(top))}), so the bundles beside it could not be "
                           "told from it. Run Do on a bundle under the bundle root")
    for step, then in chain.items():  # each step read, and read the same once walked
        now = _dir_id(step)
        if then is not None and now == then:
            continue
        if now is None:
            try:  # what keeps it from being read: gone is a move, anything else an error
                os.lstat(step)
                os.stat(step)
                err = ""
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise _Raced(step, f"went while what stands under the bundle root was read, "
                                   f"on the way to it ({exc})") from exc
            except OSError as exc:
                err = f" ({exc})"
            raise _Unwalked(step, f"could not be read{err}, on the way to it")
        raise _Raced(step, "moved while what stands under the bundle root was read, on the "
                           "way to it")
    return _Siblings(root, own, chain, ids)


def _bundle_under(rel: str) -> str:
    """The bundle that path ``rel`` under the bundle root lies in, by its path there: the
    first part, or the first two under the archive (:data:`_ARCHIVE_DIR`)."""
    parts = rel.split("/", 2)
    return "/".join(parts[:2]) if parts[0] == _ARCHIVE_DIR and len(parts) > 1 else parts[0]


def _siblings_changed(d: Path, rec: _Siblings) -> list[Path]:
    """Compare, once the builder has stopped or before a retry, what stands under the bundle
    root outside bundle ``d`` with its launch record ``rec`` (:func:`_sibling_record`,
    #1038). Each bundle where anything was made, went or changed is named on a line of its
    own, printed here as it is found, whatever the builder's exit, and its path returned. A
    directory made or changed with entries in it that differ is named through those entries
    (``completed/`` made to hold a new archive is that archive's line, not one of its own).

    The walk is held to the tree recorded at launch: each step of the way to the root must
    stand as it did then (1089's rule, :func:`_dir_id`) before the walk and again once it is
    done, and the walk itself is held to the tree it reads (:func:`_sibling_walk`). Otherwise,
    or when the walk cannot read it all (:class:`_Unwalked`, :class:`_Raced`, any other
    error), the root itself is named as not checked and returned: what was not read, or was
    read of a tree that moved under the walk, is never taken for unchanged. Nothing is written
    there. Never raises."""
    root, was = rec.root, rec.ids
    now: dict[str, tuple] | None = None
    why = ""

    def moved() -> Path | None:
        return next((s for s, then in rec.chain.items() if _dir_id(s) != then), None)

    try:
        if (step := moved()) is not None:
            why = (f"{json.dumps(str(step))}, on the way to it, no longer stands as it did when "
                   "the builder launched")
        elif (now := _sibling_walk(root, rec.own)) is None:
            why = "it stood there at launch and does not now"
        elif (step := moved()) is not None:
            why = f"{json.dumps(str(step))}, on the way to it, moved while it was walked"
    except _Unwalked as exc:
        why = f"{json.dumps(str(exc.at))} {exc.why}"
    except Exception as exc:  # noqa: BLE001 — never raises: a walk that cannot finish names it
        why = f"it could not be walked ({json.dumps(repr(exc))})"
    if why:
        with contextlib.suppress(Exception):
            print(f"leaves: {d.name} — the bundle root {json.dumps(str(root))} was not checked "
                  f"for what this unconfined builder changed outside this Do's bundle: {why}. "
                  "The state of every bundle there must not be trusted until it is checked by "
                  f"hand. {_SIBLINGS_SERIAL}", file=sys.stderr, flush=True)
        return [root]
    found = {rel: "gone" for rel in was if rel not in now}
    found |= {rel: "changed" for rel, then in was.items() if rel in now and now[rel] != then}
    found |= {rel: "made" for rel in now if rel not in was}

    def is_dir(ident: tuple) -> bool:
        return stat.S_ISDIR(ident[2])

    parents = {rel.rpartition("/")[0] for rel in found}
    groups: dict[str, list[str]] = {}
    for rel in sorted(found):
        # A directory made, or changed and still one, with entries in it that differ: those
        # entries are named, each under its own bundle, and the directory with them.
        if not (rel in parents and found[rel] != "gone" and is_dir(now[rel])
                and (found[rel] == "made" or is_dir(was[rel]))):
            groups.setdefault(_bundle_under(rel), []).append(rel)
    for key, rels in groups.items():
        top, then, at = found.get(key), was.get(key), now.get(key)
        status = ("was made" if top == "made" else
                  "is gone (moved away or removed)" if top == "gone" else
                  "was replaced" + (" by a symbolic link" if stat.S_ISLNK(at[2]) else "")
                  if top == "changed" and then[:2] != at[:2] else
                  "was closed to this user, so what is in it is no longer compared"
                  if top == "changed" and at[-1] == _CLOSED and then[-1] != _CLOSED else
                  "changed")
        inner = [r[len(key) + 1:] for r in rels if r != key]
        listed = (f": {json.dumps(inner[:_SIBLING_PATHS_SHOWN])}"
                  + (f" and {len(inner) - _SIBLING_PATHS_SHOWN} more"
                     if len(inner) > _SIBLING_PATHS_SHOWN else "")
                  if inner and status in ("was made", "changed") else "")
        with contextlib.suppress(Exception):
            print(f"leaves: {d.name} — since the bundle root was recorded, just before this "
                  f"unconfined builder launched, {json.dumps(str(root / key))}, outside this "
                  f"Do's bundle, {status}{listed}. Its state must not be trusted: check it by "
                  "hand, as nothing was undone or written there. "
                  f"{_SIBLINGS_SERIAL}", file=sys.stderr, flush=True)
    return [root / key for key in groups]


def _siblings_said(strayed: list[Path]) -> str:
    """What a refusal says of the bundles :func:`_siblings_changed` named (#1038): never the
    git-redirect wording, as those are separate findings."""
    return (f"{json.dumps([str(p) for p in strayed])} — outside this Do's bundle, under the "
            "bundle root — changed since it was recorded just before the builder launched, or "
            f"could not be checked (named above): their state must not be trusted; {_SERIALLY}")


def _after_builder(d: Path, unconfined: str, links: _GitLinks | None,
                   lane: tuple[Path, str] | None = None, *, settle: bool = True,
                   watch: _Siblings | None = None
                   ) -> tuple[list[Path], list[Path], list[Path]]:
    """Once the builder has stopped, however it ended: the one "ran unconfined" line of this
    Do when no sandbox bounded it, then :func:`_git_redirects` and, for this Do's ``lane``
    (its worktree, and the commit its HEAD was detached at when the builder launched),
    :func:`_lane_head_kept` — after :func:`_git_redirects`, whatever that found and put
    back, so a branch the builder pointed the lane's HEAD at is taken off however else it
    tampered there. ``settle``: False between two attempts of one Do, when a retry may still
    be spawned in the lane, so its launch record stays (#1052). Neither goes through a
    directory that no longer stands as it did at launch (:func:`_moved`, #1089); a path both
    name is returned once. Then, for a Do whose builder ran unconfined, ``watch``, its launch
    record of the bundle root (:func:`_sibling_record`): the bundles outside this Do's that
    changed meanwhile (:func:`_siblings_changed`, #1038), returned third and on their own,
    never among the git paths. Each is named on its own line there, so a builder that failed
    or raised, whose caller reads none of what this returns, still has them named — and each
    is handed, here, to the ``pdca flow`` run driving this Do, if one is (:func:`hold.named`,
    #1127): every way the Do ends passes through this, before the beat that ran it returns.
    Never raises."""
    if unconfined:
        with contextlib.suppress(Exception):
            print(f"leaves: {d.name} — the Do builder ran unconfined ({unconfined}): no "
                  "sandbox kept it out of the bundle or the instance root, and only the checks "
                  "after it stopped stood between them.", file=sys.stderr, flush=True)
    changed, linked = _git_redirects(d, links)
    if lane is not None:
        changed = list(dict.fromkeys(
            [*changed, *_lane_head_kept(d, *lane, links, settle=settle)]))
    strayed = _siblings_changed(d, watch) if watch is not None else []
    hold.named(d, strayed)
    return changed, linked, strayed


def _lane_head_kept(d: Path, wt: Path, launched: str, links: _GitLinks | None, *,
                    settle: bool = True) -> list[Path]:
    """The builder's lane HEAD, once it stopped (#1052): detached at launch, it must be
    detached still, at a commit git can read — whatever commit its own commits left it at. The
    builder writes its lane's git dir, so it can point HEAD at any branch (``git symbolic-ref
    HEAD refs/heads/main``, another lane's, a new name) — and the driver's next porcelain
    reset in the lane would then move or create that branch, outside every sandbox; a later
    put-back would take it for the branch the lane held. It can also leave HEAD detached at an
    id that names no commit git can read (a commit of its own whose object it removed, a
    blob's id, an id of nothing), which a symbolic-ref check alone takes for detached. Such a
    HEAD, or one git can no longer read at all, is put back detached at the commit it was
    launched at, and copy-in is refused (the path is returned), as for what
    :func:`_git_redirects` finds. Run once :func:`_git_redirects` has put back what it could:
    git is asked only of a lane whose ``.git`` and git dir lead to each other, and whose git
    dir holds no link where a reftable keeps the lane's refs (``worktree.attached``,
    ``worktree.head``, ``worktree.detach_at``; such a link is named with ``HEAD``); a HEAD git
    cannot read is written back as its file, in the lane's own git dir as its files lead there
    (``worktree._lane_git_paths``), or not at all. Once the lane reads detached at a commit
    git can read — found so, or put back so — the launch record (``worktree.record_launch``)
    is settled, unless ``settle`` is False (a retry may still be spawned there); a HEAD that
    could not be put back leaves it, so the next Do never takes the branch it names for one
    the lane held. Never raises.

    Git goes through the lane worktree, its git dir and the common dir alone: each git here
    is handed the common dir recorded at launch, so the checkout the lane was made beside is
    not asked (``worktree._lane_git_paths``). While one of those three, or a directory on the
    way to it, no longer stands as it did at launch (:func:`_name_moved`, #1089), none of
    this runs — no git, no read, no put-back, no settling: what moved is named and returned,
    and the launch record stays."""
    moved: list[Path] = [wt] if links is None else []  # nothing recorded: nothing to go by
    for p in ((wt, links.lane, links.common) if links is not None else ()):
        if p is not None:
            _name_moved(links, p, moved)
    if moved:
        with contextlib.suppress(Exception):
            print(f"leaves: {d.name} — the HEAD of this Do's lane {json.dumps(str(wt))} was not "
                  "checked, and its launch record stays: no git runs in the lane while "
                  f"{json.dumps([str(p) for p in moved])} no longer stands as it did when the "
                  "builder launched.", file=sys.stderr)
        return moved
    common = links.common
    try:
        now = worktree.attached(wt, common=common)
        at = worktree.head(wt, common=common) if now == "" else None
    except Exception:  # noqa: BLE001 — never raises: what cannot be read is put back
        now = at = None
    if now == "" and at is not None:
        if settle:
            _settle_launch(wt)
        return []
    head_file = links.lane / "HEAD" if links is not None and links.lane is not None else None
    done = False
    with contextlib.suppress(Exception):
        done = worktree.detach_at(wt, launched, common=common)
        if not done:
            # A HEAD git cannot read at all, which git then takes for no repository: put back
            # as its file (the whole HEAD, unless refs lie in a reftable), in the git dir the
            # lane's files lead to, never through a link — or, with them astray, not at all.
            found = worktree._lane_git_paths(wt, common=common)
            done = (found is not None
                    and _put_back(Path(found[0]) / "HEAD", f"{launched}\n".encode()))
        done = (done and worktree.attached(wt, common=common) == ""
                and worktree.head(wt, common=common) == launched)
    if done and settle:
        _settle_launch(wt)
    named = [head_file or wt / ".git"]
    with contextlib.suppress(Exception):
        # Where refs lie in a reftable, a link at the lane's `reftable` sends git's reads and
        # writes of the lane's refs wherever it leads; no git runs in such a lane.
        if head_file is not None and os.path.islink(head_file.parent / "reftable"):
            named.append(head_file.parent / "reftable")
    with contextlib.suppress(Exception):
        what = (f"names the branch {now}, so a reset there would move or make it" if now else
                "names no commit git can read (its object is missing, or it is no commit)"
                if now == "" else "can no longer be read by git" + (
                    f" (its git dir's `reftable`, where git keeps the lane's refs, is now a "
                    f"link: {json.dumps(str(named[-1]))})" if len(named) > 1 else ""))
        print(f"leaves: {d.name} — the HEAD of this Do's lane {json.dumps(str(wt))}, detached "
              f"at launch, {what}; "
              + (f"it was put back at {launched[:12]}." if done else
                 "it could NOT be put back: remove the lane (`git worktree remove --force "
                 "<lane>`, from the main checkout) before the next Do."), file=sys.stderr)
    return named


def _settle_launch(wt: Path) -> None:
    """``worktree.settle_launch``, never raising: a record that cannot be cleared stays, and
    the next Do then takes no branch the lane names for one it held — the safe side."""
    with contextlib.suppress(Exception):
        worktree.settle_launch(wt)


def _held_branch(d: Path, lane_wt: Path | None) -> str | None:
    """The branch reused lane ``lane_wt`` holds before this Do resets it, as a full ref name,
    for :func:`_put_back_branch` (#1052) — or None: no lane, a detached HEAD, a branch with no
    commit yet (no tree to put the lane back on), or one found while a launch is recorded for
    the lane that the driver never saw end (``worktree.launch_unsettled``). That last is what
    a driver killed while its builder ran leaves: the check of the lane's HEAD once the
    builder stops never ran, so the branch may be one the builder pointed HEAD at, and putting
    the lane back on it would hand that branch to whoever runs git there next. Such a lane is
    detached where it is — no ref moves — and named on one line; it yields nothing to put
    back. Never raises."""
    if lane_wt is None:
        return None
    try:
        held = worktree.attached(lane_wt)
        if not held:
            return None
        at = worktree.head(lane_wt)
        launch = worktree.launch_unsettled(lane_wt)
    except Exception:  # noqa: BLE001 — never raises: nothing read, nothing to put back
        return None
    if launch is None:
        return held if at is not None else None
    commit, bundle = launch
    detached = False
    with contextlib.suppress(Exception):
        detached = worktree.detach_at(lane_wt, at or commit)
    with contextlib.suppress(Exception):
        print(f"leaves: {d.name} — the lane {json.dumps(str(lane_wt))} names {held}, but the "
              f"Do that last launched a builder there ({bundle or 'its name unreadable'}) "
              "stopped before the driver checked the lane's HEAD (killed while the builder "
              f"ran), so {held} may be the builder's doing and the lane is not put back on it: "
              + (f"it is detached at {(at or commit)[:12]} now, and {held} did not move."
                 if detached else
                 f"it could NOT be detached ({held} did not move); remove the lane (`git "
                 "worktree remove --force <lane>`, from the main checkout)."),
              file=sys.stderr)
    return None


def _put_back_branch(d: Path, lane_wt: Path | None, held: str | None, *,
                     was: str | None) -> None:
    """A Do that stopped before its builder's process started — refused, its builder command
    not found, or any other error or interrupt before then — leaves a reused lane on the
    branch ``held`` it held, its index and files that branch's tree (#1052):
    ``worktree.ensure`` detached it at the base ``was`` to reset it there, and nothing of the
    builder's ran there to keep it so. The branch itself never moved. ``was`` is None when
    ``worktree.ensure`` never got as far as detaching the lane: the driver left it as it
    found it, so there is nothing to put back and nothing to say — whatever its HEAD reads as
    now, which ``worktree.reattach`` would not be asked about. A put-back that fails leaves
    the lane detached (``worktree.reattach`` names the branch last), and says so. Never
    raises."""
    if not held or lane_wt is None or was is None:
        return
    try:
        if worktree.reattach(lane_wt, held, was=was):
            return
    except Exception:  # noqa: BLE001 — never raises; said below
        pass
    with contextlib.suppress(Exception):
        print(f"leaves: {d.name} — the lane {json.dumps(str(lane_wt))} held {held} before this "
              "Do, which stopped before its builder started, and could not be put back on it "
              f"whole: it is left detached, its index and files the base's or part-way to "
              f"{held}'s. {held} itself did not move. To have the lane back on it, from the "
              "main checkout: `git worktree remove --force <lane>`, then `git worktree add "
              f"--force <lane> {held.removeprefix('refs/heads/')}`.", file=sys.stderr)


def _do_build_command(d: Path, cfg: Config, builder: LeafConfig, n: int, *,
                      target: Path, run: dict | None = None) -> None:
    """Run Do on a command backend: set up isolation, then invoke the leaf resiliently.

    Every failure here — setup or invocation — still reaches `build.error.log` and is still
    re-raised, so `flow._isolate` contains it and drops just this bundle: an INVOCATION
    failure is recorded attempt by attempt by `_invoke_leaf_resilient`, a SETUP failure by
    the caller's capture.

    The builder writes into an output directory of its own (``$PDCA_DO_OUTPUT``, #976);
    after it exits 0 the driver copies the Do-owned names in (:func:`_bring_in`). ``run``
    receives ``owned`` and ``staging`` for the caller's failure report. ``target`` is the
    brief's target checkout as :func:`do_build` read and held it before taking the lane lock
    (#1029).

    A reused lane that held a branch is put back on it, whole, by every way this Do can stop
    before its builder is spawned — a refusal, an error in any step of the setup, a builder
    command that could not be started, an interrupt (:func:`_put_back_branch`, #1052) — and
    by none after: once the builder's process has started, the lane holds what it did.
    """
    run = {} if run is None else run
    # The git hold again (#1029), now that the lane lock is held and right before
    # `worktree.ensure` runs git, with the lane's own state this time: what `do_build` read
    # before waiting for the lock can be stale.
    _git_hold_before_do(d, cfg, target, lane=True)
    # What copy-in may bring in, read from the brief BEFORE the builder starts (#976).
    owned = run["owned"] = _do_owned_names(d)
    # The branch a reused lane holds, read before `worktree.ensure` detaches it to reset it
    # (#1052) — none while a launch the driver never saw end is recorded for the lane.
    lane_wt = worktree._wt_dir(target) if cfg.worktree else None
    held = _held_branch(d, lane_wt)
    try:
        _do_build_launch(d, cfg, builder, n, target=target, run=run, owned=owned)
    except BaseException:
        if not run.get("spawned"):
            # No builder process started, so this Do's own launch record, if it wrote one,
            # records nothing a builder did: settled, then the lane put back.
            if run.get("launch") is not None:
                _settle_launch(run["launch"])
            _put_back_branch(d, lane_wt, held, was=run.get("base"))
        raise


def _do_build_launch(d: Path, cfg: Config, builder: LeafConfig, n: int, *, target: Path,
                     run: dict, owned: list[str]) -> None:
    """:func:`_do_build_command` from the lane's reset on: isolation, the builder's launch and
    what follows once it stops. ``run`` also receives the ``base`` a reused lane's HEAD was
    detached at (``worktree.ensure``), ``launch``, the lane whose launch this Do recorded
    (``worktree.record_launch``), and ``spawned``, how many builder processes have started
    (#1052)."""
    # Isolate Do in a per-cycle worktree off the base (issue #94) so the host's
    # primary checkout is never mutated. None ⇒ no worktree; a real checkout whose base ref
    # won't resolve RAISES (#235).
    wt = worktree.ensure(d, cfg, record=run)
    profile = cfg.profile(builder)
    # The tree the builder edits (#1029): the worktree; with no worktree by design, the
    # target checkout outside the instance; refused here otherwise — an isolation failure
    # included, which never falls back to the operator's checkout — before an output
    # directory exists.
    edit_root = _builder_edit_root(d, cfg, wt, target)
    # The builder's output directory (#976), fresh for this Do and shared by its retries. A
    # claude builder (any cwd-discovery family) RUNS in it (#1054); a codex builder is
    # granted it, never the bundle (#1031), and every other family with a grounding flag is
    # granted it beside the bundle (#230) (:func:`_builder_launch`, below).
    out = run["staging"] = _new_output_dir(d, cfg, wt)
    env = {"PDCA_WORKTREE": str(wt)} if wt else {}
    env[DO_OUTPUT_ENV] = str(out)
    if not profile.native_guard or _guard_left_behind(profile):
        # A family without its own PreToolUse STOP hook gets the driver's `gh`
        # PATH shim — the same builder_guard rules, enforced vendor-neutrally. So does a
        # `cwd_discovery` family other than claude whose hook is its own (#1054): it found
        # that hook from the instance root, and it runs from its output directory now.
        env = guard.shim_env(cfg, env)
    # The builder runs on the SAME resilient path as the reviewer and both advisories
    # (#537). It was the one of them still on plain `_invoke`, so no builder failure was
    # ever retried — on the leaf where an attempt costs the most. The shipped attempt
    # budget, backoff and transient rule are reused as they are; a substantive failure is
    # still not retried. `memory_log` is left to the wrapper's `_memory_log_for`
    # derivation, as at the other three call sites: build.error.log → build.memory.jsonl,
    # the same file this call used to name explicitly (#420 unchanged).
    #
    # Attempt 1 is sent the task prompt, built here. A retry is told its predecessor died
    # mid-flight and that anything it finds is that attempt's residue
    # (`_build_prompt(dead_attempts=…)`) — `worktree.ensure` and the output directory were
    # set up once, above, so both still hold whatever the dead attempt left. Each retry
    # gets the rubric text read here (#976): reading it again would re-create a snapshot a
    # dead attempt deleted, and hide that from the audit. The bundle, though, a retry reads
    # as it was at launch: what the attempts before it changed there is put back first and
    # what they planted is taken out, or the retry is not spawned (#920). `spent` counts
    # the attempts actually spawned (the wrapper asks for attempt N's prompt right before
    # spawning it), which is what the failure report names — not the budget. A codex
    # builder's TMPDIR, in the output directory, is made afresh for each retry, or that
    # retry is not spawned either (`prompt_for`, #1031).
    try:
        # The lane must be detached at launch (#1052), so a commit of the builder's there moves
        # the lane's own HEAD, never a branch every worktree shares — a lane made off a local
        # branch (the default-branch fallback) or reused while it held one included.
        # `worktree.ensure` left it so; a lane git cannot show detached refuses Do here. The
        # commit its HEAD is at is read too, for the check once the builder stops
        # (:func:`_lane_head_kept`). Before the record below, which follows the last git the
        # driver runs.
        launched = None
        if wt is not None:
            launched = worktree.head(wt) if worktree.attached(wt) == "" else None
            if launched is None:
                raise _refuse(d, f"the lane {json.dumps(str(wt))} could not be shown detached "
                                 "at the base: it holds a branch the driver could not detach, "
                                 "or a HEAD git cannot read, and a commit the builder made "
                                 "there would move that branch. The builder was not started. "
                                 "Remove the lane (`git worktree remove --force <lane>`, from "
                                 "the main checkout); the next Do makes it again.")
        # What tells git where the edited tree's repository is (#1029), recorded after the last
        # git the driver runs before launch; checked once the builder stops. It may refuse, so
        # it comes before the driver's own Do-time writes into the bundle.
        links = _git_links(d, wt, target)
        # Where and how the builder runs (#1054): a claude builder's cwd is seeded here, from
        # what was just recorded, or Do is refused before an attempt is counted.
        launch = _builder_launch(d, cfg, builder, profile, out, edit_root, links, env)
        rubric = rubric_mod.for_builder(d, cfg, worktree_root=wt)
        first = _build_prompt(d, cfg, worktree_root=wt, output_dir=out, rubric=rubric,
                              edit_root=edit_root)
        # An audited file the driver cannot read refuses Do (#920), so it is looked for
        # before the attempt is counted.
        _refuse_unreadable(d, _unreadable(_bundle_listing(d, owned), owned))
        # What stands under the bundle root outside this bundle (#1038), for a builder that
        # runs unconfined only: a confined one cannot write there, so none is walked. Checked
        # once the builder stops and before each retry (`_after_builder`). A record something
        # else changed while it was read is taken again (`_Raced`). A root that does not
        # stand, this bundle not under it, a link to a directory there, what cannot all be
        # recorded (`_Unwalked`) or a root that changed on every try refuses Do here, before
        # the attempt is counted; nothing the driver writes from here to the spawn lies there
        # (the attempt ledger and the rubric snapshot are this bundle's, the lane's launch
        # record lies beside the lane).
        watch = _sibling_record(d, cfg) if launch.unconfined else None
        if launched is not None:
            # The launch, on disk beside the lane before the builder is spawned (#1052): a
            # driver killed while the builder runs never checks the lane's HEAD once it stops,
            # and the record it leaves keeps the next Do from taking a branch the builder
            # pointed HEAD at for the one the lane held (`_held_branch`). Settled by that check
            # (`_lane_head_kept`), or on the way out when no builder process started. One
            # that cannot be written refuses Do, before the attempt is counted.
            try:
                worktree.record_launch(wt, launched, d.name)
            except OSError as exc:
                raise _refuse(d, f"the launch of this Do's builder could not be recorded beside "
                                 f"its lane {json.dumps(str(wt))} ({json.dumps(str(exc))}), so "
                                 "a driver killed while the builder ran would leave no trace "
                                 "of it. The builder was not started. Fix what the error "
                                 "names (the lane's parent directory must be writable), then "
                                 "re-run.") from exc
            run["launch"] = wt
        # The attempt is counted once nothing is left that refuses Do before launch (#1029):
        # a refused Do — an isolation failure included — counts none.
        _record_loop_attempt(d, n, builder, cfg)
        # The pre-launch listing (#976), taken LAST — after the driver's own Do-time writes
        # (the attempt ledger, the rubric snapshot) — and the builder is judged against it.
        before = _bundle_listing(d, owned)
        # …with the launch bytes of what it audits, held in driver memory to put back what
        # the builder changes (#920). What it cannot read now refuses Do here, though the
        # attempt is then counted: it became unreadable after the check above.
        hold = _take_hold(d, before, owned)
        # …and a claude builder's seed (#1054), read back once more as the last thing before
        # attempt 1 is spawned, as each retry's is right before its own (`prompt_for`). One
        # that no longer reads as the driver wrote it refuses Do here, though the attempt is
        # then counted: it changed after the read-back that recorded it.
        if launch.seed is not None and (why := _seed_changed(out, launch.seed)):
            raise _refuse(d, f"the claude builder's seed no longer reads back as the driver "
                             f"wrote it: {why}; it is never run on a seed the driver could not "
                             "verify, and was not started.")
    except BaseException:
        _drop_output_dir(cfg, out)  # nothing was launched: nothing in it is the builder's
        raise
    unconfined = launch.unconfined
    # What the driver seeded in the output directory for THIS Do (#1054): only that counts as
    # nothing when a Do with no patch decides whether the builder left work there.
    seed = launch.seed
    spent = 0
    lane = (wt, launched) if wt is not None and launched else None
    between: list[Path] = []  # what the check before a retry found (#1052)
    outside: list[Path] = []  # …in other bundles, for an unconfined builder (#1038)
    unseeded: list[str] = []  # …and in the seed (#1054)
    unfresh: list[str] = []   # …and in a codex builder's TMPDIR (#1031)

    def prompt_for(attempt: int) -> str:
        nonlocal spent
        if attempt > 1:
            # The lane as the attempt before left it is checked before a retry is spawned
            # there, as once the builder stops for good (#1052): what tells git where a
            # repository is (#1029), and the lane's HEAD — each put back as there, the launch
            # still recorded. A retry is not spawned on anything found: it would build on it,
            # and its commit would move a branch the HEAD names. Nor is one spawned after an
            # unconfined attempt changed another bundle (#1038): keyed on this launch's own
            # record (`watch`), as no "ran unconfined" line is printed here.
            changed, linked, strayed = _after_builder(d, "", links, lane, settle=False,
                                                      watch=watch)
            if changed or linked or strayed:
                between[:] = list(dict.fromkeys([*changed, *linked]))  # each named once
                outside[:] = strayed
                raise _RetryHalt(attempt)
            if not hold.before_retry(d, before, owned):
                raise _RetryHalt(attempt)  # attempt N is not spawned (#920)
            # A claude builder's seed, read back right before the retry is spawned (#1054), as
            # attempt 1's was: the attempt before may have changed it, and Claude Code reads it
            # afresh at each spawn. A retry is not spawned on one that reads otherwise.
            if seed is not None and (why := _seed_changed(out, seed)):
                unseeded[:] = [why]
                raise _RetryHalt(attempt)
            # A codex builder's TMPDIR, made afresh for the retry (#1031): the attempt before
            # may have left it holding its own files, replaced it or removed it, and `TMPDIR`
            # still names it. A retry is not spawned unless the new one reads back empty.
            if launch.tmp is not None and (why := _fresh_builder_tmp(launch.tmp)):
                unfresh[:] = [why]
                raise _RetryHalt(attempt)
        spent = attempt
        if attempt == 1:
            return first
        return _build_prompt(d, cfg, worktree_root=wt, dead_attempts=attempt - 1,
                             output_dir=out, rubric=rubric, edit_root=edit_root)

    def started() -> None:
        # The builder's process has started (`_invoke`, once its spawn succeeded): from here
        # on the lane holds what the builder does, so no put-back (#1052). A command that
        # could not be started (not installed, not executable) never gets here.
        run["spawned"] = run.get("spawned", 0) + 1

    redirects: tuple[list[Path], list[Path], list[Path]] = ([], [], [])
    try:
        try:
            # Watch the output directory, where the builder writes, so the heartbeat shows
            # patch.diff / build-notes.md appearing there.
            err = _invoke_leaf_resilient(
                builder, launch.workdir, prompt_for,
                error_log=d / BUILD_ERROR_LOG,
                label=f"Do {d.name}",
                status=lambda: progress.bundle_activity(out, ("patch.diff", "build-notes.md")),
                # Tier 3: show the builder's live tool-use. The codex and gemini screens
                # composed their argv from this same value (`_codex_launch`, #1031;
                # `_gemini_launch`, #1098).
                stream_json=_BUILDER_STREAM,
                env=env, extra_argv=launch.extra or None, cfg=cfg,
                profile=launch.profile, on_spawn=started, drop_env=launch.drop_env,
            )
        finally:
            # The builder has stopped, however it ended: before the driver runs git again
            # (copy-in's checks, the gates), what tells git where a repository is gets
            # checked and put back, and an unconfined run says so, once per Do (#1029); so
            # does a lane HEAD the builder attached to a branch or left unreadable (#1052).
            # A codex builder's TMPDIR goes, before copy-in and any drop of the output
            # directory, which then read it as if it had never been written (#1031). An
            # unconfined builder's other bundles are compared with launch (#1038), each
            # changed one named there, unless the check before a retry already named them.
            if launch.tmp is not None:
                _drop_builder_tmp(launch.tmp)
            redirects = _after_builder(d, unconfined, links, lane,
                                       watch=None if outside else watch)
    except _RetryHalt as halt:
        # What an earlier attempt changed or planted could not all be put back or taken out,
        # a Check or sign-off file is there, the bundle could not be listed, or a Ctrl-C
        # landed inside a put-back (#920) — or the lane held what the check before a retry
        # refuses (`between`, #1052), an unconfined attempt changed another bundle
        # (`outside`, #1038), a claude builder's seed no longer read back as the driver
        # wrote it (`unseeded`, #1054), or a codex builder's TMPDIR could not be made
        # afresh (`unfresh`, #1031) — so attempt N was not spawned. The refusal is
        # the driver's, not the builder's: `_RetryHalt` got past the wrapper's `except
        # Exception`, so no record was settled to say the builder failed, and this clean-up
        # and its one line are the only ones. An interrupt that landed inside a put-back
        # (`hold.stopped`) goes on once that line is out.
        why = "; ".join(w for w in (
            f"{json.dumps([str(p) for p in between])} — what tells git where a repository "
            "and its settings are, or which branch a reset moves — changed, held a symbolic "
            "link or could not be checked (named above)" if between else "",
            _siblings_said(outside) if outside else "") if w) or (
            "the claude builder's seed no longer reads back as the driver wrote it: "
            f"{unseeded[0]}" if unseeded else
            "the codex builder's TMPDIR, which each retry gets afresh, "
            f"{unfresh[0]}" if unfresh else
            "the bundle could not be shown to read as it did at launch")
        how = (f"failed on attempt {halt.attempt - 1} and was stopped before attempt "
               f"{halt.attempt} started" if hold.stopped is not None else
               f"failed on attempt {halt.attempt - 1} and was not retried, as {why}")
        try:
            line = _after_builder_line(d, before, owned, how, hold)
        except Exception:  # noqa: BLE001 — the refusal must still be raised
            line = None
        _drop_output_dir(cfg, out, only_if_empty=True, seed=seed)
        refused = _refuse(d, line or (
            f"after the builder failed on attempt {halt.attempt - 1}, {why}, so attempt "
            f"{halt.attempt} was not started and nothing was copied in."))
        hold.raise_stopped()
        raise refused from None
    except OSError as unwritable:
        # The bundle could not hold the builder's settled record. The wrapper raises that
        # write's OSError FROM the builder's own failure; Do's contract is that the
        # builder's failure — not the bookkeeping about it — reaches the flow (#286).
        err = unwritable.__cause__
        if err is None:  # an OSError of the builder's own: it may have planted first (#976)
            _clean_after_builder(d, before, owned, "failed", hold)
            _drop_output_dir(cfg, out, only_if_empty=True, seed=seed)
            hold.raise_stopped()
            raise
        print(f"leaves: {d.name} — could not write {BUILD_ERROR_LOG} ({unwritable})",
              file=sys.stderr)
    except BaseException as exc:
        # The builder (or the wrapper) raised, or a KeyboardInterrupt / SystemExit landed
        # while it ran (#976). It may have planted first, so it gets the failed builder's
        # clean-up before the error goes on — or, once its line is out, an interrupt that
        # landed inside a put-back (#920).
        _clean_after_builder(d, before, owned,
                             "failed" if isinstance(exc, Exception) else "was stopped", hold)
        _drop_output_dir(cfg, out, only_if_empty=True, seed=seed)
        hold.raise_stopped()
        raise
    if err is None:
        # Copy-in is refused when the builder changed what tells git where a repository is
        # — put back or not: nothing the driver ran since went through it (#1029) — or
        # attached its lane's HEAD to a branch (#1052), or, unconfined, changed another
        # bundle (#1038): each finding in its own words, joined when both are found.
        changed, linked, strayed = redirects
        why = "; ".join(w for w in (
            f"while the builder ran, "
            f"{json.dumps([str(p) for p in dict.fromkeys([*changed, *linked])])} "
            "— what tells git where a repository and its settings are, or which branch a "
            "reset moves — changed, held a symbolic link or could not be checked (named "
            "above)" if changed or linked else "",
            _siblings_said(strayed) if strayed else "") if w)
        try:
            taken = _bring_in(d, out, before, owned, hold, refuse_with=why, seed=seed)
        except BaseException as exc:
            # A refusal cleaned up and printed its line itself; anything else (an I/O
            # failure copy-in undid, an interrupt) gets the same clean-up as above.
            if not isinstance(exc, DoRefused):
                _clean_after_builder(d, before, owned,
                                     "exited" if isinstance(exc, Exception) else "was stopped",
                                     hold)
            # Kept for the report if not empty.
            _drop_output_dir(cfg, out, only_if_empty=True, seed=seed)
            hold.raise_stopped()
            raise
        # Taken in: the output directory has served its purpose. Else kept, unless empty.
        _drop_output_dir(cfg, out, only_if_empty=not taken, seed=seed)
        return
    # A failed builder copies nothing in (#976). What it planted goes and what it changed
    # is put back (#920), named on one line with any later-beat file it left; that never
    # masks its own failure, re-raised below (an interrupt that landed inside a put-back
    # goes on instead, once that line is out).
    _clean_after_builder(d, before, owned, "failed", hold)
    _drop_output_dir(cfg, out, only_if_empty=True, seed=seed)
    hold.raise_stopped()
    if getattr(err, "transient", False):
        print(f"leaves: {d.name} — transient: the builder leaf exited "
              f"{getattr(err, 'returncode', '?')} on transient infra (before emitting any "
              "work, or on its own report of a transient API error), the class of "
              "failure the harness retries to absorb; not absorbed after "
              f"{spent} attempt(s).", file=sys.stderr)
    raise err


def _build_prompt(d: Path, cfg: Config | None = None, *,
                  worktree_root: Path | None = None, dead_attempts: int = 0,
                  output_dir: Path | None = None, rubric: str | None = None,
                  edit_root: Path | None = None) -> str:
    # `output_dir` (#976) — where the builder writes its three outputs, never the bundle.
    # `edit_root` (#1029) — the tree the builder edits. Named only when there is no worktree
    # (it is then the target checkout, never the instance root); with a worktree, or None,
    # the prompt is byte-identical.
    # `rubric` (#976) — the rubric text, read once per Do by the caller so a retry never
    # re-reads (and so re-creates) the snapshot; None reads it here.
    # `dead_attempts` (#537) — how many earlier attempts of THIS Do's builder died before
    # this one was spawned. 0 (every caller but a retry) adds nothing, so the prompt is
    # byte-identical; otherwise the retry notice sits between the task and the rubric.
    # The target repo's standing rubric (#314), so the builder self-reviews against
    # the same criteria the reviewer will apply — the asymmetry that costs a
    # guaranteed round. "" when unconfigured, so the prompt is byte-identical.
    # APPENDED, not prepended (#314 review): prefixing glued the rubric's last rule
    # straight onto "You are the Do builder…" with no separator, merging the two
    # instructions. The task prompt also reads better first — the rubric is a standing
    # constraint on the work, not the framing for it.
    # `worktree_root` is what `worktree.ensure` ACTUALLY returned — None when there is no
    # worktree by design (a setup failure refuses Do since #1029). Passing it explicitly is the
    # only way the rubric lookup can tell "this lane is mine and live" from "this lane is
    # mine and stale": a failed ensure() leaves the directory and its owner stamp behind,
    # so an ownership check alone would still prefer a tree the builder is not editing.
    if rubric is None:
        rubric = (rubric_mod.for_builder(d, cfg, worktree_root=worktree_root)
                  if cfg is not None else "")
    out = (f"{output_dir} (also in ${DO_OUTPUT_ENV})" if output_dir is not None
           else f"${DO_OUTPUT_ENV}")
    in_place = (f"There is no worktree for this Do: make the target-source edits in the "
                f"target checkout {edit_root}, never in the harness instance; cite path:line "
                "against it. " if worktree_root is None and edit_root is not None else "")
    # The instance root (#1054): a claude builder no longer runs there, so neither the project
    # instructions it loaded from there nor the project files its role names by a relative
    # path are found from its cwd. The prompt names both, read-only: it writes none of them,
    # nor the bundle its brief is in.
    instance = ""
    if cfg is not None:
        told = [str(Path(cfg.root) / name) for name in _INSTANCE_INSTRUCTIONS
                if os.path.isfile(Path(cfg.root) / name)]
        instance = (f"The harness instance root {cfg.root} is READ-ONLY to you, as is the "
                    "bundle directory. "
                    + (f"Read its project instructions first ({', '.join(told)}): your working "
                       "directory does not load them. " if told else "")
                    + "The project files your role names by a relative path (pdca.toml, "
                      "docs/INTEGRATION.md, …) are there too, not in your working directory. ")
    return (
        f"You are the Do builder. Read {d}/brief.md. {instance}If $PDCA_WORKTREE is set, make ALL "
        "target-source edits there — it is an isolated git worktree off the target's base "
        "(the host's primary checkout is NOT touched); cite path:line against it. "
        f"{in_place}Build to "
        "satisfy the brief's **Success "
        "criterion** (the real end result), not a narrower proxy — an item is done only "
        "when that end result holds, proven red→green; a green mechanical check on "
        "something adjacent is not done. If brief.md names a **Planning artifact** (an "
        "ADR / proposal / spec), READ that document — it is the authoritative plan and the "
        "brief only points at it; build to it and cite it. If brief.md carries an '## Iteration N — "
        "carry-forward' block, address it (the previous attempt's rationale + failing "
        "gate) and do NOT repeat the rejected approach. Produce, in your output directory "
        f"{out} — NOT in the bundle directory {d}, which you must not write (the driver "
        "copies these three outputs into it after you exit, and nothing else): "
        "(1) patch.diff — a unified diff against the brief's target branch; "
        "(2) the test file the brief names, at that relative path under your output "
        "directory, red before the fix and green after; "
        "(3) build-notes.md — your rationale (withheld from the reviewer). Cite "
        "path:line on the target branch for every change. To run the test red→green, "
        "use the project's own test runner (it provides a timeout and whatever "
        "environment it is configured for); do NOT hand-roll your own runner command "
        "(a raw container or ad-hoc test invocation) — it has no timeout and can hang "
        "forever, stalling the cycle. "
        "Do NOT assume the runner gives you a display / GUI / other rich runtime: if it "
        "is headless, a test that imports a heavy module (a GUI toolkit, etc.) AT LOAD "
        "can crash it (and recur every iterate-do) — keep the unit under test "
        "import-light by extracting the logic into an import-free module and testing "
        "that, which must still drive the PRODUCTION code, not a copy. If the behaviour "
        "is IRREDUCIBLY GUI/display/IO-bound and no honest headless test can exercise "
        "production, do NOT fabricate a stand-in / mock / parallel re-implementation that "
        "passes vacuously — ship patch.diff, explain in build-notes WHY it isn't "
        "headless-testable plus concrete manual-validation steps, and ship NO test rather "
        "than a fake one (the honest 'unverifiable' result surfaces a NEEDS-HUMAN item in "
        "§6 for the human to validate at sign-off). Make the patch commit-ready for the "
        "TARGET repo: run the project's "
        "configured formatter / commit hooks before declaring done — the publish commit "
        "runs the target's own hooks (formatter/linters), which no PDCA gate models, so a patch the target's "
        "commit hook would reject is not done even if every gate is green. Do NOT push, "
        "open, or mark any PR ready."
    ) + (_retry_notice(d, dead_attempts, worktree_root, output_dir)
         if dead_attempts else "") + rubric


def _retry_notice(d: Path, dead_attempts: int, worktree_root: Path | None,
                  output_dir: Path | None = None) -> str:
    """What a RETRIED builder is told about the attempt(s) that died before it (#537).

    `worktree.ensure` runs once per Do, before the retry wrapper, so a retry opens the
    same worktree and output directory (#976) its predecessor was working in. Unwarned,
    it can read a partial patch.diff / build-notes.md / test file there as a finished
    build and exit 0, and a half-written attempt is then reported as the leaf's success.
    Every sentence is true of the disk as it is when the retry is spawned: the output
    directory is fresh at the start of each Do, so anything of this kind in it was left by
    an earlier attempt of THIS Do; and the pointer at the error log is given only when the
    per-attempt record (#540) is there to read.
    """
    record = d / BUILD_ERROR_LOG
    log = (f" The harness's record of how it died (exit status and captured stderr tail) "
           f"is in {record}." if record.is_file() else "")
    edits = ("any change already in the worktree ($PDCA_WORKTREE) — it is NOT reset "
             "between attempts" if worktree_root is not None else
             "any source edit already made in place")
    where = output_dir if output_dir is not None else f"${DO_OUTPUT_ENV}"
    before = "attempt" if dead_attempts == 1 else f"{dead_attempts} attempts"
    return (
        f"\n\nRETRY NOTICE — this is attempt {dead_attempts + 1} of this Do's builder leaf. "
        f"The previous {before} died MID-FLIGHT (exited non-zero); the work was NOT "
        f"finished.{log} Any patch.diff, build-notes.md or test file you find in your "
        f"output directory {where}, and "
        f"{edits}, is INCOMPLETE RESIDUE of an attempt that did not finish: verify it "
        "against the brief's Success criterion and complete or replace it. Never treat any "
        "of it as evidence the work is done, and re-run the test red→green yourself rather "
        "than trust a result you did not observe."
    )


def _stub_build(d: Path, cfg: Config) -> None:
    test_rel = (brief.test_files(d / "brief.md") or [Path("test_stub.py")])[0]
    test_path = d / test_rel
    test_path.parent.mkdir(parents=True, exist_ok=True)
    test_path.write_text(
        "# Stub regression test shipped by the Do leaf (vertical slice).\n"
        "def test_placeholder():\n    assert True\n",
        encoding="utf-8",
    )
    (d / "patch.diff").write_text(
        "# Stub patch produced by the Do leaf for the vertical slice.\n"
        "# A real builder writes a unified diff here.\n"
        f"# (the shipped test is {test_rel})\n",
        encoding="utf-8",
    )
    (d / "build-notes.md").write_text(
        "# Build notes (builder rationale — withheld from the reviewer)\n\n"
        "Stub Do leaf. A real builder records here why this change, what was\n"
        "tried, and what was ruled out. The reviewer never sees this file.\n",
        encoding="utf-8",
    )


# What every harness-authored reviewer / advisory prompt tells its leaf to end with (#541).
# One instruction, one spelling, three prompts. The trailer is the leaf's own statement that
# it finished the file: `assemble.leaf_status` looks for it as the artifact's last non-blank
# line, and an artifact that ends with it is read as a real verdict whatever its body quotes.
# Its absence changes nothing. An artifact without it (a leaf that ignores this, or a
# third-party leaf that never saw this prompt) is classified exactly as it was before the
# trailer existed, and whether an artifact is filed at all never depends on it: keeping a dead
# attempt's leftover file out of the bundle is `_LeafHarvest`'s ownership check, which does
# not read the trailer. So the instruction says only what the trailer does. It must not
# threaten a cost for leaving it off — there is none, and a leaf told that a report without
# the trailer is not read as its verdict could leave it off on purpose, to hold a report back.
# Instructed rather than stamped by the harness after the fact, deliberately: only the writer
# can say it finished, and a stamp applied to whatever is at the path would re-assert exactly
# the assumption #541 removed.
#
# Appended LAST, as its own paragraph, at the point each prompt is composed — after the
# project rubric where the leaf gets one — so it is the final thing the leaf reads. An
# instruction that says "nothing may follow it" must not itself be followed by more prompt.
_COMPLETION_INSTRUCTION = (
    "\n\nWhen {artifact} is complete, end it with this exact line, on its own, as the very last "
    f"line of the file: {assemble.LEAF_COMPLETE_TRAILER} — it tells the harness this file is "
    "your finished report. Nothing may follow it."
)


# ----------------------------------------------------------------------------
# Leaf 2 — Check reviewer (headless, decorrelated, advisory): check-review.md.
# ----------------------------------------------------------------------------
def reviewer_input_paths(d: Path) -> list[Path]:
    """The exact files the reviewer receives — build-notes.md is not among them."""
    return [d / name for name in REVIEWER_INPUTS]


_REVIEW_PROMPT = (
    "You are the Check reviewer — advisory, artifact-only, decorrelated from the "
    "builder. You have ONLY patch.diff, brief.md, check-gates.json and the round's "
    "frozen gate evidence in gate-logs/ in this directory (build-notes.md is "
    "deliberately withheld). A check-gates.json row's `log` key names its "
    "gate-logs/<rule_id>.log — the gate's FULL captured output plus a header giving the "
    "exact cmd, cwd and PDCA_WORKTREE it ran under. When you cannot re-run a gate "
    "yourself — the wrappers named in `oracle` are instance-root/$PDCA_WORKTREE-scoped "
    "and are NOT runnable from $PDCA_TARGET — READ THAT LOG and adjudicate the row from "
    "it; the oracle being absent from the target checkout is expected and is not by "
    "itself a finding. Reserve the 'gate not reproducible / oracle missing' NEEDS-HUMAN "
    "for a row that has NO log (no `log` key, a `log_error`, or a file that is not "
    "there). A row whose `result` is `deferred` is NOT a green to reproduce and NOT a "
    "finding: the gate ran, found its subject absent BY DESIGN (the artifacts it audits "
    "are drafted later), and its substantive verdict is owed to a gate that re-runs it at "
    "publish — the row's evidence line says which. Record it `N/A` with that reason and do "
    "NOT escalate it to NEEDS-HUMAN. A row whose `result` is `pending` was NOT RUN, by "
    "design: it declares `rounds = \"settled\"` and runs once, on the round handed to the "
    "human, after this review — expected, NOT a finding; record it `N/A` with that reason and "
    "do NOT escalate it to NEEDS-HUMAN. Write check-review.md: open it "
    "with a one-line outline of the task under review (the bug to fix / functionality to "
    "implement), then a complete verdict table — one row for EVERY element of the "
    "5/5/1 matrix, in order:\n"
    # Bare labels, no `{elem} — ` prefix: the Item cell is matched exactly against the label
    # (#408), and a listed prefix is what reviewers copied into it.
    + "\n".join(f"  {label}" for _elem, label, _kind, _oracle in gates.canonical_elements())
    + "\nFormat it as a Markdown table `| Item | Verdict | Basis |`, the Item column "
    "carrying the element label EXACTLY as listed above (no element-id prefix, no added "
    "words), the Verdict one of PASS / FAIL / NEEDS-HUMAN / "
    "N/A, the Basis a one-line reason you re-derived yourself (cite path:line where "
    "you can) — state the DECISION OWED (the context + impact the verdict turns on, "
    "what the human must decide and why), not a restatement of the implementation, "
    "especially for NEEDS-HUMAN rows. Emit NEEDS-HUMAN for the always-human items (validation "
    "fitness-to-purpose, contested root-cause, ambiguous scope) — each NEEDS-HUMAN "
    "row becomes a §6 item the human must clear. On the "
    + " and ".join(f"'{label}'" for elem, label, _kind, _oracle in gates.canonical_elements()
                   if elem in assemble._PROMOTABLE_ELEMENTS)
    + " rows ONLY, when your NEEDS-HUMAN concern is an IMPLEMENTATION defect the builder "
    "can fix by iterating (a logic bug, a missed case, a weak or incorrect test), write the "
    "Verdict `NEEDS-HUMAN [impl]` so the driver routes it straight back to Do; keep plain "
    "`NEEDS-HUMAN` there for a concern that needs a human decision (scope, root cause, "
    "fitness-to-purpose). Never tag any other row `[impl]` — it is ignored there. Do not "
    "omit a row; use N/A with a "
    "reason when an element does not apply. For a visual / manual-repro NEEDS-HUMAN row, "
    "verify what you can yourself — where feasible, exercise the change with the patch "
    "applied at $PDCA_TARGET (run the relevant test, or start/drive the app if the runner "
    "allows), observe, and report; only where it genuinely can't be driven, hand the human "
    "concrete runnable steps, not a bare 'needs manual check'. If a verdict turns on an "
    "investigation, run it and show the result directly — don't ask whether to investigate. "
    "Ground every cited path:line on the target source at $PDCA_TARGET. When the bundle "
    "carries a patch, $PDCA_TARGET is a DISPOSABLE git-self-contained copy — the base as "
    "one local commit, patch.diff applied uncommitted on top — so the independent "
    "red→green re-run is executable in place: `git stash` restores the pre-fix tree, "
    "`git stash pop` re-applies the patch, and no write of yours can reach the real "
    "checkout. Otherwise treat $PDCA_TARGET as read-only. "
    "if $PDCA_TARGET is unset, ground against patch.diff alone — do NOT search other "
    "checkouts on the machine. If $PDCA_TARGET is SET yet stale or unreadable (its base "
    "lags what the patch was built/verified against — a dependent/stacked cycle's base "
    "routinely trails its prerequisite until it merges), that is a target-state caveat, "
    "NOT a patch defect: note the staleness and ground the affected citations on "
    "patch.diff. Do NOT present a stale- or unreadable-target 'patch cannot apply / does "
    "not compile' as a blocking C4 (verification) FAIL — that fabricates an ordering-gate "
    "blocker for a patch that is in fact correct."
)


def _reviewer_target(d: Path, cfg: Config) -> Path | None:
    """The local target checkout the reviewer grounds its citations on, or None (#75/#120).

    Prefer the per-cycle **worktree** (#94): it is fetched + pinned to
    ``<base_remote>/<base>`` and carries the patch, so the reviewer grounds on the *same*
    base the gates ran against — not the human's sibling working checkout, which can lag
    ``origin/<base>`` (a false "patch cannot apply" C4) or be sandbox-unreadable (#120).

    When no worktree exists (isolation off / non-git target), fall back to the resolved
    sibling checkout — but first ``git fetch`` it so grounding sees the current base. The
    fetch is **non-destructive** (refs only): never ``reset``/``checkout`` the human's
    working tree. Best-effort: any failure yields None and the reviewer grounds on the diff.

    A worktree is handed on only once its files are checked as any lane's are before the
    driver runs git there (``worktree._lane_git_dir``, #1052): :func:`_reviewer_repo` runs
    ``git archive`` in it as the driver, and a filter its ``config.worktree`` or a
    repository its ``.git`` leads to names would run then. One refused so yields None.
    """
    wt = worktree.path(d, cfg)
    if wt is not None:
        return wt if worktree._lane_git_dir(wt) is not None else None
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    try:
        repo_spec, _base, _slug = publish._resolve_target(d)
        if not repo_spec:
            return None
        p = publish._checkout_path(cfg, repo_spec)
        if not p.exists():
            return None
        # Refresh refs so a lagging sibling doesn't drift the reviewer's grounding; do NOT
        # touch the working tree (it is the human's checkout). Best-effort.
        subprocess.run(["git", "-C", str(p), "fetch", cfg.base_remote],
                       capture_output=True, text=True)
        return p
    except Exception:  # noqa: BLE001 — grounding access is best-effort, never fatal
        return None


def _reviewer_repo(d: Path, target: Path, sandbox: Path) -> Path | None:
    """A DISPOSABLE, git-self-contained copy of ``target`` inside the reviewer sandbox —
    the tree the reviewer may re-run the red→green on (issue #419).

    The review contract asks the reviewer to independently re-verify C4 against
    ``$PDCA_TARGET``: restore the pre-fix state, run the bundle's test, re-apply
    (``git stash`` / ``git stash pop``). The tree :func:`_reviewer_target` resolves cannot
    host that inside the reviewer's confinement: a linked worktree's git metadata — its
    index included — lives under the PRIMARY checkout's ``.git/worktrees/<name>/``
    (its ``.git`` is an absolute pointer, ``worktree.py:14-16``), and stash writes objects
    into the shared ``.git/objects`` — both outside the granted dir and read-only to the
    leaf. So every index-writing git op failed and the C4 verification claim landed in §6
    NEEDS-HUMAN on every cycle instead of being mechanically re-checked.

    Shape: ``<sandbox>/target`` holding the target's base tree as ONE local commit with
    the bundle's ``patch.diff`` applied UNCOMMITTED on top — exactly the state the
    reviewer must stash away, and the state the lane worktree itself carries (base
    checked out, patch applied uncommitted), so ``HEAD`` of the source IS the pre-fix
    tree. The copy's whole ``.git`` lives inside the sandbox cwd, so the pre-fix restore
    + re-apply write nothing anywhere near the primary checkout's git metadata; the
    source repo is only ever READ (``git archive`` / ``rev-parse``). Identity and signing
    are pinned in the copy's local config so ``git stash`` (which commits) cannot depend
    on the operator's global git config.

    Only for a bundle WITH a patch: with nothing to stash there is no re-run, and
    read-only grounding on the real checkout serves citations better (full history).
    **Best-effort**, mirroring :func:`_seed_sandbox_gate_logs`: any failure — a non-git
    target, an archive/extract/apply error — degrades to None with a stderr note and the
    caller falls back to grounding on ``target`` directly; never an aborted Check.
    """
    patch = d / "patch.diff"
    try:
        patch_text = patch.read_text(encoding="utf-8") if patch.is_file() else ""
    except (OSError, UnicodeDecodeError):
        patch_text = ""
    if not patch_text.strip() or not (target / ".git").exists():
        return None
    dest = sandbox / "target"

    def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True)

    try:
        # READ-ONLY against the source: export the tree at HEAD (the pre-fix base — the
        # patch sits uncommitted on top of it in the lane) without touching its index.
        archive = _run(target, "archive", "--format=tar", "HEAD")
        if archive.returncode != 0:
            raise OSError(archive.stderr.decode(errors="replace").strip()
                          or "git archive failed")
        base = _run(target, "rev-parse", "HEAD").stdout.decode(errors="replace").strip()
        dest.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
            try:
                tf.extractall(dest, filter="data")
            except TypeError:  # Python 3.11.0–3.11.3: no filter= yet (PEP 706 backport)
                tf.extractall(dest)
        for args in (("init", "-q"),
                     # stash COMMITS: pin identity + signing in the copy's own config so
                     # the re-run cannot depend on the operator's global git config.
                     ("config", "user.name", "pdca-reviewer"),
                     ("config", "user.email", "pdca-reviewer@localhost"),
                     ("config", "commit.gpgsign", "false"),
                     # -f: a tracked-but-gitignored file in the base must not drop out.
                     ("add", "-A", "-f"),
                     ("commit", "-q", "--allow-empty", "-m", f"pre-fix base {base}"),
                     ("apply", str(patch.resolve()))):
            done = _run(dest, *args)
            if done.returncode != 0:
                raise OSError(
                    f"git {args[0]}: {done.stderr.decode(errors='replace').strip()}")
        return dest
    except Exception as exc:  # noqa: BLE001 — materialization is best-effort, never fatal
        print(f"leaves: could not materialize a git-writable reviewer copy of {target} "
              f"({exc}); the leaf grounds on the target read-only and the red→green "
              "re-run may land in §6", file=sys.stderr)
        shutil.rmtree(dest, ignore_errors=True)
        return None


def run_review(d: Path, cfg: Config) -> None:
    inputs = reviewer_input_paths(d)
    assert (d / "build-notes.md") not in inputs, "independence contract violated"

    if cfg.reviewer.mode == "command":
        _run_review_sandboxed(d, cfg)
        return
    _stub_review(d, cfg)


def review_never_ran(d: Path) -> bool:
    """True iff the reviewer leaf left no settled account of this Check round (#369/#540).

    ``state.leaf_ran_and_failed`` is the engine's failed-leaf discriminator (#138): a
    reviewer that ran and SPENT its attempts left a settled ``state.REVIEW_ERROR_LOG``
    (and a §6 placeholder review); a successful run removed any stale log. So no
    check-review.md and no *settled* log means the reviewer never finished — either it
    never started (the beat died in the window between the gate write and the leaf) or a
    death inside its retry loop left an unfinished record (#540). Both are "not yet run",
    never "ran and failed", and the leaf is safe (and necessary) to run now: the
    alternative is a bundle reaching sign-off with no review of the diff at all.
    """
    return (not (d / "check-review.md").exists()
            and not state.leaf_ran_and_failed(d / state.REVIEW_ERROR_LOG))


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
    projects: list[str]   # each one's `projects`, where the leaf's outputs are saved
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


def _deny_credentials(policy: dict) -> dict:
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
    kept = _Kept([spelling for config in configs for spelling in _spellings_along(config)],
                 [spelling for config in configs
                  for spelling in _spellings_along(config / _CLAUDE_PROJECTS)],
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


def _operator_denies(homes: list[Path], harness: list[str]) -> tuple[list[str], ...]:
    """The operator's OWN denies from each Claude Code config dir's ``settings.json`` (#936),
    as ``(denyRead paths, Read rules, allowRead paths, envVars names)``. ``--setting-sources
    project`` drops them, and they only take away, so a confined leaf's seed carries them.

    An ``allowRead`` gives reading back inside a denied region, so one is carried only when it
    is no pattern, lies under a ``denyRead`` of the same file with ``..`` folded, and in each
    spelling (:func:`_allow_spellings`) every link resolves and it meets nothing the harness
    denies (``harness``). A NUL entry is dropped too; each drop is named on stderr.
    Best-effort: a file it cannot read costs these extras, never the harness's policy."""
    paths: list[str] = []
    rules: list[str] = []
    allows: list[str] = []
    names: list[str] = []
    dropped: list[str] = []
    for config in _claude_config_dirs(homes):
        src = config / "settings.json"
        try:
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
        print("leaves: from your user settings, "
              f"{', '.join(dict.fromkeys(dropped))} NOT carried into the leaf's policy (a NUL, "
              "or an allowRead that is a pattern, lies outside your own denyRead, passes a link "
              "that cannot be followed or reaches a location the harness denies)",
              file=sys.stderr)
    return paths, rules, allows, names


def _carry_operator_denies(policy: dict) -> dict:
    """Add the operator's own denies (:func:`_operator_denies`) to a seeded policy beside the
    harness's (:func:`_deny_credentials`), in place."""
    box = policy["sandbox"]
    filesystem = box["filesystem"]
    paths, rules, allows, names = _operator_denies(_credential_homes(), filesystem["denyRead"])
    filesystem["denyRead"] = list(dict.fromkeys(filesystem["denyRead"] + paths))
    if allows:
        filesystem["allowRead"] = list(dict.fromkeys(allows))
    env = box["credentials"]["envVars"]
    have = {var["name"] for var in env}
    env += [{"name": name, "mode": "deny"} for name in dict.fromkeys(names) if name not in have]
    permissions = policy["permissions"]
    permissions["deny"] = list(dict.fromkeys(permissions["deny"] + rules))   # the harness's first
    return policy


# ---- #936: which Check leaves the harness confines -------------------------------------------
# A confined leaf's flag is LITERAL, never a profile's `settings_scope_argv`, which an override
# can empty or widen to `user,…` (the operator's settings would load beside the policy).
_CLAUDE_SCOPE_ARGV = ("--setting-sources", "project")
# Taken at their WORD, argv unread: codex keeps its own `--sandbox` (#981), gemini gets no
# harness confinement (#982). A Check leaf with NO family is a claude one (round-9 sign-off).
_NOT_CLAUDE_FAMILIES = frozenset({"codex", "gemini"})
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


class _LeafNotSpawned(Exception):
    """A Check leaf the harness will not spawn (#936); the message says why."""


class _Confinement(NamedTuple):
    """The spawn's one reading of a Check leaf (:func:`_check_leaf_confinement`)."""
    confined: bool                    # always seeded, `_CLAUDE_SCOPE_ARGV`, `profile` pinned
    profile: families.FamilyProfile   # what drives the spawn (`_invoke`'s ``profile``)
    deny_always: bool = False         # seeded #935's deny even when nothing is granted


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


def _unconfinable_argv(words: list[str]) -> str:
    """Why ``words``, a Check leaf's CONFIGURED argv, is none of the allowed shapes, or ``""``
    when it is one. Word by word, no shell parsing; the first word that does not fit is named,
    with its index."""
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
        elif name not in _CLAUDE_VALUE_OPTIONS | _CLAUDE_LIST_OPTIONS:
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


def _unconfinable_env(environ) -> str:
    """Why the flow's environment would keep a confined leaf from the seeded policy
    (:data:`_REFUSED_ENV`), or ``""``. Names the variable, never its value."""
    for name, why in _REFUSED_ENV.items():
        if environ.get(name):
            return f"the flow's environment sets `{name}`, {why}; unset it for the flow"
    return ""


def _names_claude_code(argv: list[str]) -> bool:
    """Whether a piece of ``argv`` (each word split on whitespace, no shell parsing) has
    basename ``claude`` or names Claude Code's npm package. It decides one warning only."""
    return any(os.path.basename(piece) == "claude" or "@anthropic-ai/claude-code" in piece
               for word in argv for piece in str(word).split())


def _note_ignored_overrides(family: str, table: dict, pinned: families.FamilyProfile) -> None:
    """One stderr line naming each profile field ``[families.<family>]`` (``table``) sets, to
    the built-in's own value or not: a confined leaf ignores them all."""
    ignored = [key for key in table if key in vars(pinned) and key != "name"]
    if ignored:
        print(f"leaves: [families.{family}] {', '.join(ignored)} ignored for this Check "
              "leaf: the harness confines it to its seeded sandbox policy, so it runs on the "
              f"built-in {pinned.name} profile"
              + ("" if pinned.name == "claude" else ", with no Claude Code flags of its own (set "
                 "`family = \"claude\"` to run on claude's)") + " (#936)", file=sys.stderr)


def _check_leaf_confinement(cfg: Config, leaf: LeafConfig) -> _Confinement:
    """Whether the harness confines this Check reviewer or advisory (#936): the ONE reading of
    the leaf that decides its seed, its scope flag and the profile it spawns with.

    * ``claude``, or no family: confined on the built-in claude profile when its configured
      argv is an allowed shape (:func:`_unconfinable_argv`); otherwise :class:`_LeafNotSpawned`
      names the word. An unlisted launcher or option is refused by design.
    * codex and gemini (:data:`_NOT_CLAUDE_FAMILIES`): taken at their word, seeded as before.
    * any other family: confined in an allowed shape, on the built-in generic profile;
      otherwise run as before, but always seeded #935's deny (``deny_always``).

    An unconfined leaf whose argv names Claude Code gets one stderr warning, nothing more. A
    confined one is still refused for a leaf value opening with ``-`` (:data:`_LEAF_VALUE_KEYS`)
    or a refused flow variable (:func:`_unconfinable_env`). It spawns on the BUILT-IN profile:
    every profile field that adds argv can be overridden, and lands after the argv read here."""
    resolved = cfg.profile(leaf)
    key = (leaf.family or "").strip().lower() or "claude"   # none: a claude one, its table too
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
        return _Confinement(False, resolved, deny_always=not at_its_word)
    for name in _LEAF_VALUE_KEYS:
        if str(getattr(leaf, name, "") or "").startswith("-"):
            raise _LeafNotSpawned(f"its `{name}` key opens with `-`, so the harness would hand "
                                  "Claude Code an option where it passes that key's value")
    if why := _unconfinable_env(os.environ):
        raise _LeafNotSpawned(why)
    pinned = families.BUILTIN["claude" if key == "claude" else "generic"]
    _note_ignored_overrides(key, cfg.families.get(key) or {}, pinned)
    return _Confinement(True, pinned)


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
    * ``[leaves.sandbox] network_access`` (codex) — ``--sandbox workspace-write`` has no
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
    * ``network.allowedDomains`` (#277) — the reviewer's prior-art check needs the
      closed/rejected-PR corpus (``gh pr list --state closed`` → api.github.com). Blocked, it
      cannot be settled mechanically and is forced NEEDS-HUMAN on *every* bundle.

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
    The **codex** family sandbox (``codex exec --sandbox workspace-write``) is not configured by
    this file at all — it reads none of it. Its grants ride on ``argv`` instead: ``[leaves.sandbox]
    network_access`` opens its socket/network layer, which is the only thing that reaches the
    docker socket *or* api.github.com there (#291, :func:`_sandbox_argv`).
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


def _confine_and_seed(cfg: Config, leaf: LeafConfig, sandbox: Path, error_log: Path,
                      unavailable: Callable[[str, str], None]):
    """Both Check sites' one reading of ``leaf`` (#936): seed ``sandbox`` and return the
    profile the leaf spawns with and its sandbox flags; or ``None`` when it is NOT spawned.
    That is filed as a leaf that never ran: ``_FAIL_STARTUP`` through the site's own
    ``unavailable``, as a spawn's ``OSError`` is (:func:`_failure_class`), never
    ``_FAIL_SANDBOX`` (only the vendor's evidence sets it), the error log written FIRST and
    SETTLED, so ``review_never_ran``, the CHECKED-resume skip and the §6 placeholder take
    their existing routes; a stale memory log is cleared, as the retry loop does."""
    try:
        confine = _check_leaf_confinement(cfg, leaf)
        seeded = _seed_sandbox_settings(cfg, sandbox, confine.profile, confined=confine.confined,
                                        deny_always=confine.deny_always)
        return confine.profile, _sandbox_argv(cfg, confine.profile, seeded=seeded,
                                              confined=confine.confined)
    except _LeafNotSpawned as exc:
        reason = (f"{exc}; so the harness did NOT spawn the leaf: it would have re-run the "
                  "bundle's code outside the sandbox policy that keeps your credentials from it"
                  ).replace("<!--", "<! --")
    memory_log = _memory_log_for(error_log)
    if memory_log is not None:
        with contextlib.suppress(OSError):
            memory_log.unlink(missing_ok=True)
    try:
        _replace_record(error_log, state.settled_record(
            "----- not spawned: the harness could not confine the leaf to the sandbox policy "
            f"it must run under -----\n{state.neutralize_leaf_text(reason)}\n\n"))
    except OSError as log_exc:
        print(f"leaves: could not write {error_log.name} ({log_exc})", file=sys.stderr)
    unavailable(reason, _FAIL_STARTUP)
    return None


def _run_review_sandboxed(d: Path, cfg: Config) -> None:
    """Run the reviewer in a temp dir holding ONLY the reviewer inputs.

    This makes the independence contract mechanical, not prompt-based: with the
    reviewer's cwd containing no build-notes.md, the builder's framing cannot
    leak in even though the model has a Read tool. check-review.md is copied back.
    """
    with tempfile.TemporaryDirectory(prefix="pdca-review-") as tmp:
        sandbox = Path(tmp)
        for name in REVIEWER_INPUTS:
            src = d / name
            if src.exists():
                shutil.copy2(src, sandbox / name)
        # …and the round's frozen gate evidence, which check-gates.json rows reference by
        # a bundle-relative `gate-logs/<rule_id>.log` path (#403): without it the leaf is
        # asked to adjudicate rows whose whole basis is one `cd` away and unreachable.
        _seed_sandbox_gate_logs(d, sandbox)
        # Seed unconditionally: flag families need it to resolve `--agent` (#161);
        # for inline families it is harmless (role prompts only, never build-notes).
        _seed_sandbox_agents(cfg, sandbox)
        # …and the project's sandbox policy, which is likewise invisible from a temp cwd
        # (#261) — without it a loopback-socket runtime test can't bind, so it can never
        # earn an automated red→green at Check. One reading of the leaf decides that seed, its
        # flags and its profile, or that it is NOT spawned (#936), before `_invoke`.
        error_log = d / state.REVIEW_ERROR_LOG

        def unavailable(reason: str, failure: str) -> None:
            _review_unavailable(d, reason, failure=failure, error_log=error_log)

        if (got := _confine_and_seed(cfg, cfg.reviewer, sandbox, error_log, unavailable)) is None:
            return
        profile, flags = got
        # Ground citations on the brief's target checkout (#75): name it via $PDCA_TARGET
        # so the reviewer doesn't wander into unrelated checkouts. For a bundle WITH a
        # patch, what is handed is a disposable git-self-contained copy INSIDE the
        # sandbox (#419): the lane worktree's git index/objects live under the PRIMARY
        # checkout's .git (worktree.py:14-16) — outside any granted dir and read-only to
        # the leaf — so the contract's own pre-fix restore (`git stash`) could never run
        # against it. The copy's .git is sandbox-local: stash/unstash work, and the
        # primary checkout's git metadata sees no writes. Independence holds — the copy
        # is materialized from the target source + patch.diff, never build-notes.md.
        target = _reviewer_target(d, cfg)
        repo = _reviewer_repo(d, target, sandbox) if target is not None else None
        grounded = repo if repo is not None else target
        env = {"PDCA_TARGET": str(grounded)} if grounded else None
        # The grounding grant (claude: --add-dir) is only needed for a target OUTSIDE
        # the sandbox cwd. When the sandbox-local copy is handed, granting the real
        # checkout too would hand a read+write family (codex --add-dir,
        # families.py:112-113) the shared lane worktree for no reviewer need.
        extra_argv = ([profile.grounding_flag, str(target)]
                      if repo is None and target and profile.grounding_flag else [])
        # The confinement flag rides on `seeded` (a file that is not there must not cost
        # the leaf its ambient sandbox, #290); the codex network grant does not (#291).
        extra_argv += flags
        # A transient reviewer death (before emitting any work, or on its own report of a
        # transient API error) is retried with backoff before it degrades to a §6
        # placeholder; the failed attempts' stderr and stream report land in error_log.
        # `_LeafHarvest` owns check-review.md across those attempts (#541): a file a dead
        # attempt left in the sandbox is withdrawn into error_log as that attempt dies, so
        # what lands in the bundle is the LIVE attempt's own work or nothing at all. A
        # vendor sandbox that could not start is filed as such (#934): `bash` reads the live
        # attempt's stream, and the shared account turns it into `sandbox-empty`.
        bash = _BashSandboxProbe()
        empty = "reviewer produced no check-review.md"
        _LeafHarvest(
            produced=sandbox / "check-review.md", dest=d / "check-review.md",
            unavailable=unavailable,
            failed_reason="reviewer leaf failed",
            empty_reason=empty, explain=_sandbox_account(bash, empty),
        ).run(
            # The closing instruction goes AFTER the project rubric (#541), so it is the
            # last thing the reviewer reads, rubric or not.
            cfg.reviewer, sandbox,
            _REVIEW_PROMPT + rubric_mod.for_reviewer(d, cfg)
            + _COMPLETION_INSTRUCTION.format(artifact="check-review.md"),
            error_log=error_log,
            label=f"Check review {d.name}",
            status=lambda: progress.bundle_activity(sandbox, ("check-review.md",)),
            stream_json=True,  # Tier 3 (no-op unless the reviewer family has a stream)
            env=env, extra_argv=extra_argv, cfg=cfg, on_event=bash,
            profile=profile,   # the pinned built-in one for a confined leaf (#936)
        )


# How a reviewer / advisory leaf failed (#138, #278). The split that matters downstream is
# INFRA (infrastructure stopped it before a review came back) vs SUBSTANTIVE (the leaf itself
# yielded nothing usable) — but the infra shapes need different *actions* from the operator,
# so keep them distinct.
# transient: died of transient infra — before emitting any work, or on its own report of
#   a transient API error — and retries did not recover it.
# substantive: ran and failed any other way (a signal death and a spent usage limit
#   included), no usable verdict.
_FAIL_TRANSIENT = "transient"
_FAIL_STARTUP = "startup"          # never ran at all — could not be launched, or refused (#936)
_FAIL_SUBSTANTIVE = "substantive"
# Launched, but the vendor sandbox the harness seeded it with could not start on this host
# (#526), so nothing it tried ran. Never inferred from an exception alone, as the others
# are: only the vendor's own evidence of the sandbox failing sets it
# (:class:`_BashSandboxProbe`, :func:`_sandbox_refusal`), so an ordinary empty result
# stays substantive.
_FAIL_SANDBOX = "sandbox"
# …and the one shape that is none of those (#541): the leaf RAN and exited 0, but a dead
# attempt's file could not be taken off the artifact path, so nothing there can be
# attributed to it. Only :class:`_LeafHarvest` can raise it. A distinct FAILURE CLASS, not a
# distinct status token: it selects its own prose in :func:`_unavailable_classification` and
# shares the default `human-empty` marker with the substantive shape, because what every
# machine reader takes from a marker — is this a placeholder, and the §6 / §10 label for why
# (#526) — is true of both: no usable verdict reached the bundle. The distinction that
# matters here is one a human reads, so it lives in the prose.
_FAIL_UNOWNED = "unowned"


def _failure_class(exc: Exception | None) -> str:
    """Classify a failed leaf invocation.

    A :class:`LeafError` means the child actually ran: ``transient`` (it died of a rate
    limit / 5xx / network blip before emitting any work, or on its own report of one after
    working — :attr:`LeafError.transient`) or substantive (any other way it can fail, a
    signal death or a spent usage limit included). But a **startup** failure never produces a
    LeafError at all — the spawn raises ``FileNotFoundError`` before one exists, when the
    configured binary is absent or not executable (the canonical ``[Errno 2] … 'codex'``).
    Reading ``.transient`` off such an exception yields ``False``, so it was reported as "the
    leaf ran but did not yield a usable verdict" — for a leaf that never started (PR #285
    review). It is infra, and it is precisely the case #278 exists to distinguish; but a
    *plain* re-run fails the same way, so it is not the same action as a transient blip."""
    if isinstance(exc, LeafError):
        return _FAIL_TRANSIENT if exc.transient else _FAIL_SUBSTANTIVE
    if isinstance(exc, OSError):  # FileNotFoundError / PermissionError from the spawn
        return _FAIL_STARTUP
    return _FAIL_SUBSTANTIVE


def _review_unavailable(d: Path, reason: str, *, failure: str = _FAIL_SUBSTANTIVE,
                        error_log: Path | None = None) -> None:
    """Write a placeholder review flagging the gap as a §6 NEEDS-HUMAN, so a failed or
    interrupted reviewer leaves a re-runnable bundle — not a half-checked one that
    crashes assemble. The bundle still reaches sign-off; accept is blocked (C6).

    ``failure`` (see :func:`_failure_class`) classifies the placeholder (#138) so the human
    can tell infra — a transient blip, or a leaf that never started — from a reviewer that
    genuinely needs a human; when an ``error_log`` with the failed attempts' output exists,
    the placeholder points at it."""
    print(f"leaves: {d.name} — advisory review unavailable ({reason})", file=sys.stderr)
    (d / "check-review.md").write_text(
        "# Advisory review — NOT COMPLETED\n\n"
        f"The reviewer did not produce a verdict table ({reason}).\n\n"
        + _unavailable_classification(failure, error_log)
        # Defined in `assemble`, which recognises this exact row as no verdict (#409).
        + f"- NEEDS-HUMAN — {assemble.REVIEW_UNAVAILABLE_FINDING}\n",
        encoding="utf-8",
    )


def _unavailable_classification(failure: str, error_log: Path | None) -> str:
    """Shared classification block for a failed reviewer/advisory placeholder (#138):
    name the failure class and point at the captured error log when present.

    Leads with a machine-readable leaf-status marker (#278). Without it, an empty advisory
    artifact is ambiguous — "the adversary ran and found nothing" reads exactly like "the
    adversary never ran", so an infra failure (no Docker, missing binary) presents as a clean
    adversarial pass and the operator has to hand-annotate "infra, not substance". `assemble`
    reads the marker and labels the §6 row accordingly.

    Every infra shape (transient, startup, sandbox) carries an infra marker — no review came
    back either way — but their prose differs, because the operator's next action
    does: a transient blip is safe to re-run as-is; a leaf that never started will fail the
    same way until its command is fixed; a leaf whose seeded sandbox could not start (#526)
    will fail the same way until the HOST can start it.

    The un-owned shape (#541) is the one that gets prose WITHOUT a marker of its own. Its leaf
    RAN and exited 0, so "leaf did not run" would be false of it; it takes the default
    `human-empty` instead, which is true of it: no usable verdict reached the bundle. What a
    token cannot carry (that a dead attempt's file could not be taken off the artifact path,
    and that the remedy is to clear whatever blocked the withdrawal) is spelled out in the
    prose below, where the human reads it.

    The marker only ever says WHY an artifact is a placeholder. Whether it IS one is settled
    by the completion trailer the leaf writes as its artifact's last line
    (:func:`assemble.leaf_status`), which no placeholder here carries. So the status table
    does not grow to tell real from placeholder, and it stays closed at the four in
    ``assemble._LEAF_STATUS_LABEL``: the un-owned shape shares `human-empty` rather than
    adding one."""
    status = {
        _FAIL_TRANSIENT: assemble.LEAF_STATUS_INFRA,
        _FAIL_STARTUP: assemble.LEAF_STATUS_STARTUP,
        _FAIL_SANDBOX: assemble.LEAF_STATUS_SANDBOX,
    }.get(failure, assemble.LEAF_STATUS_HUMAN)
    marker = f"<!-- pdca:leaf-status {status} -->\n\n"
    if failure == _FAIL_TRANSIENT:
        kind = ("**transient infra — safe to re-run.** The leaf exited non-zero either "
                "before emitting any work or on its own report of a transient API error "
                "(a lost connection, an overload or 5xx, a passing rate-limit rejection), "
                "and retries did not recover it — so it hit a rate limit or a transient "
                "API/network error rather than finishing its review of the diff; a sibling "
                "advisory leaf of a different family may already have covered it.")
    elif failure == _FAIL_STARTUP:
        kind = ("**startup infra — the leaf never ran.** Its configured command could not be "
                "launched at all (the binary is absent, or not executable), or the harness did "
                "not launch it: the harness could not write the sandbox policy the leaf must "
                "run under, or the leaf's command is not one the harness can confine (the error "
                "log names which). Either way nothing reviewed the diff — this is NOT an empty "
                "verdict. A plain re-run will fail the same way: fix the leaf's `argv` / PATH, "
                "or what the error log names, first (`pdca doctor` checks each command leaf's "
                "CLI), then re-run.")
    elif failure == _FAIL_SANDBOX:
        kind = ("**sandbox infra — the vendor sandbox could not start on this host.** The "
                "harness runs this leaf under a sandbox that must refuse rather than run "
                "unconfined (`failIfUnavailable`); on this host that sandbox could not start, "
                "so no command the leaf tried ever ran, and it delivered no review — this is "
                "NOT a reviewed-and-found-nothing result. A plain re-run will fail the same "
                "way: the HOST has to be able to start the sandbox (bubblewrap + socat "
                "installed, and unprivileged user namespaces allowed — on Ubuntu, "
                "`kernel.apparmor_restrict_unprivileged_userns=1` denies them), then re-run.")
    elif failure == _FAIL_UNOWNED:
        kind = ("**un-owned artifact — the leaf RAN and exited 0, but nothing could be filed "
                "as its work.** A file an earlier, DEAD attempt had left at the artifact path "
                "could not be withdrawn, and what is there is still that file — so filing it "
                "would report a dead attempt's text as this leaf's verdict. (Had the live "
                "attempt written over it, that would be ITS work and would have been filed.) "
                "The dead attempt's own text is quoted in the error log; read it, clear "
                "whatever blocked the withdrawal, then re-run the leaf.")
    else:
        kind = ("**substantive — needs a human.** The leaf ran but did not yield a usable "
                "verdict; do not assume an infra blip.")
    log_ref = ""
    if error_log is not None and error_log.exists():
        log_ref = f" See `{error_log.name}` in this bundle for the captured error."
    return f"{marker}Failure class: {kind}{log_ref}\n\n"


# Stub bases per 5/5/1 element — what a real reviewer would re-derive; the offline
# stub asserts the same complete table shape every command-mode reviewer must emit.
_STUB_BASIS = {
    "C1": "brief.md present and parsed",
    "C2": "stub: reproduction red pre-fix",
    "C3": "patch.diff present — one logical fix",
    "C4": "stub red→green confirmed",
    "C5": "stub: fix addresses the cited root cause",
    "T1": "bundle structure complete",
    "T2": "no forbidden constructs",
    "T3": "imports resolve in a clean env",
    "T4": "commit-msg / branch-target / version conform",
    "T5": "conformance judgment clear",
    "V":  "is this the right thing at all? (always-human by design)",
}


def _stub_review(d: Path, cfg: Config) -> None:
    # Emit the SAME complete 5/5/1 verdict table the command-mode reviewer must
    # produce: every element a row, all PASS except the always-human validation cell
    # (NEEDS-HUMAN by design — it becomes the §6 item the human clears).
    rows = ["| Item | Verdict | Basis |", "|------|---------|-------|"]
    for elem, label, _kind, _oracle in gates.canonical_elements():
        verdict = "NEEDS-HUMAN" if elem == "V" else "PASS"
        rows.append(f"| {label} | {verdict} | {_STUB_BASIS.get(elem, '')} |")
    (d / "check-review.md").write_text(
        "# Cross-vendor reviewer (advisory, artifact-only)\n\n"
        f"Reviewer family: {cfg.reviewer.family or 'stub'}. "
        "Inputs: patch.diff, brief.md, check-gates.json (build-notes.md withheld).\n\n"
        "## Per-item verdicts (5 correctness · 5 conformance · 1 validation)\n"
        + "\n".join(rows)
        + "\n\nValidation fitness-to-purpose stays NEEDS-HUMAN by design — the human "
        "decides at sign-off.\n"
        # The stub closes its artifact exactly as a command-mode leaf is told to (#541):
        # it really did finish, so the offline path must not be the one shape the harness
        # cannot recognise as complete.
        f"\n{assemble.LEAF_COMPLETE_TRAILER}\n",
        encoding="utf-8",
    )


# ----------------------------------------------------------------------------
# Optional advisory reviewer leaves (issue #64) — an OPEN, role-distinct set of extra
# advisory reviewers (e.g. a correctness-bug + reuse/cleanup code-review lens), each a
# reviewer-shaped leaf. Always advisory: they write check-advisory-<id>.md and their
# NEEDS-HUMAN findings route into SUMMARY §6; they never gate. Conditioned per-bundle by
# an optional ``when`` ({field, substring}) brief match — empty ⇒ always run.
# ----------------------------------------------------------------------------
def advisory_artifact(d: Path, leaf_id: str) -> Path:
    """The artifact path an advisory leaf writes (parallel to check-review.md)."""
    return d / f"check-advisory-{leaf_id}.md"


def advisory_error_log(d: Path, leaf_id: str) -> Path:
    """The captured-error tail an advisory leaf leaves per failed attempt (#138/#540) —
    named beside :func:`advisory_artifact` so the writer and the CHECKED-resume
    discriminator (#369, ``only_missing`` below) share one spelling. Whether one of these
    means "ran and FAILED" is ``state.leaf_ran_and_failed``, never its existence."""
    return d / f"check-advisory-{leaf_id}.error.log"


def _advisory_leaf(spec: dict, table: str, leaf_id: str) -> LeafConfig:
    """The :class:`LeafConfig` for one ARRAY-form advisory spec — ``[[leaves.advisory]]``
    (#64) and ``[[leaves.plan_advisory]]`` (#301) alike.

    One constructor for both, because these tables are built from raw spec dicts here
    rather than by ``Config.leaf()``: a per-leaf key added there reaches only the NAMED
    ``[leaves.*]`` tables and is silently dropped for the array-form ones. ``memory_max``
    (#420) is the case in point — a documented per-leaf bound that did nothing for the
    advisory leaves, which are exactly the ones a run fans out CONCURRENTLY and therefore
    the hungriest pool to bound."""
    return LeafConfig(
        mode=spec.get("mode", "stub"), family=spec.get("family", ""),
        argv=list(spec.get("argv", [])), agent=spec.get("agent", ""),
        model=spec.get("model", ""), effort=spec.get("effort", ""),
        memory_max=memory_max_value(spec.get("memory_max", ""),
                                    f"[[leaves.{table}]] '{leaf_id}'.memory_max"),
    )


def _advisory_applies(spec: dict, d: Path) -> bool:
    """True iff this advisory leaf should run for bundle ``d``. Its ``when`` ({field,
    substring}) matches a brief field case-insensitively; absent ⇒ always run. Delegates to
    the shared :func:`_when_matches` (issue #152) — one predicate for both the advisory leaf
    and the builder variant, no second implementation."""
    return _when_matches(spec.get("when"), d, default=True)


def _selected_with(spec: dict, other: dict) -> bool:
    """True iff every bundle that selects advisory leaf ``spec`` (:func:`_advisory_applies`)
    selects ``other`` too, as far as the two ``when`` conditions show without a bundle, which
    ``pdca doctor``'s Check-leaf memory budget does not have (#1043): ``other`` has no
    condition, or looks in the same brief field (in any case, as :func:`brief.field` reads
    it) for a substring of what ``spec`` looks for. ``False`` wherever the two conditions
    alone do not settle it."""
    want = _when_needle(other.get("when"))
    if not want:
        return True
    have = _when_needle(spec.get("when"))
    return bool(have) and want in have and (
        str((spec.get("when") or {}).get("field", "")).lower()
        == str((other.get("when") or {}).get("field", "")).lower())


def _advisory_prompt(spec: dict, leaf_id: str, rubric: str = "") -> str:
    role = spec.get("role") or "review the patch for correctness bugs and reuse / " \
        "simplification / efficiency cleanups"
    return (
        f"You are an ADVISORY code reviewer — lens: {role}. You have ONLY patch.diff, "
        "brief.md, check-gates.json and the round's frozen gate evidence in gate-logs/ "
        "here (build-notes.md is withheld) — a row's `log` key names its "
        "gate-logs/<rule_id>.log, the gate's full output, which is how you adjudicate a "
        "gate you cannot re-run (#403); ground every "
        "cited path:line on the target source at $PDCA_TARGET, never other checkouts. "
        f"Write check-advisory-{leaf_id}.md: a short list of findings, each a Markdown "
        "bullet with a path:line. Every NEEDS-HUMAN bullet (each becomes a SUMMARY §6 "
        "item) MUST carry exactly one tag. If the finding is an IMPLEMENTATION defect the "
        "builder can fix by iterating — a logic bug, a missed case, a weak or incorrect "
        "test, a conformance nit — write it '- NEEDS-HUMAN [impl] — ', so the driver can "
        "route it straight back to Do without spending the human's attention (issue #264). "
        "If it needs a human ARCHITECTURAL / scope / fitness-to-purpose decision, write it "
        "'- NEEDS-HUMAN [human] — '. Decide which for every bullet; an untagged bullet is "
        "read as [human]. You are ADVISORY — you "
        "never gate; the human decides at sign-off. If you find nothing, say so explicitly."
    ) + rubric + _COMPLETION_INSTRUCTION.format(   # last, after the rubric (#541)
        artifact=f"check-advisory-{leaf_id}.md")


def _resolved_builder_family(d: Path) -> str:
    """The family of the builder that actually ran, read from the last ``loop-telemetry.json``
    attempt (issue #200 — the entry :func:`_record_loop_attempt` wrote in Do). This is the
    *resolved* fact, so it holds whichever way the backend was chosen — an explicit
    ``Do model`` (#167), difficulty routing (#134) or escalation (#135). Best-effort: an
    absent / garbled file ⇒ ``""`` (unknown), never a crash."""
    path = d / "loop-telemetry.json"
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        attempts = data.get("attempts") if isinstance(data, dict) else None
        if attempts:
            return str(attempts[-1].get("family", "") or "")
    except (ValueError, OSError, AttributeError, IndexError):
        pass
    return ""


def _decorrelation_note(d: Path, msg: str) -> None:
    """Record an advisory-selection lapse (issue #200) as a §6 item. Written as a
    check-advisory-*.md so :func:`assemble.assemble_summary` folds its NEEDS-HUMAN line into
    §6 like any advisory finding — a human sees that decorrelation didn't hold for the bundle."""
    advisory_artifact(d, "decorrelation").write_text(
        "# Advisory review — decorrelation\n\n- NEEDS-HUMAN — " + msg + "\n", encoding="utf-8")


def _select_advisory(specs: list[dict], d: Path, cfg: Config) -> list[dict]:
    """Apply the advisory-selection policy (issue #200) to the already-``when``-filtered
    ``specs``. Default (``mode`` unset) returns them unchanged — every applicable leaf runs
    (#64). Under ``mode = "vendor-complement"`` the list is a VENDOR POOL: return the single
    leaf whose ``family`` differs from the builder that ran, so a Codex-built bundle gets a
    Claude advisory and vice-versa, automatically. If no different-vendor leaf exists (or the
    builder family is unknown) fall back to the first applicable leaf rather than skip review
    — a same-vendor review still beats none — and record the lapse in §6.

    Two steps, the choice (:func:`_advisory_choice`) and its record
    (:func:`_file_selection`), so the concurrent Check pool (#1043) can choose before any
    leaf starts and file the record only once the chosen leaf has run
    (:func:`_run_picked_advisory`)."""
    chosen, lapse = _advisory_choice(specs, d, cfg)
    _file_selection(d, cfg, lapse)
    return chosen


def _file_selection(d: Path, cfg: Config, lapse: str) -> None:
    """The record a vendor-complement selection (#200) leaves in the bundle: a prior
    attempt's decorrelation note removed, and this one's written when the selection had to
    fall back (``lapse``, :func:`_advisory_choice`). Nothing under the default selection."""
    if cfg.advisory_selection.get("mode") != "vendor-complement":
        return
    advisory_artifact(d, "decorrelation").unlink(missing_ok=True)  # a prior attempt's note
    if lapse:
        _decorrelation_note(d, lapse)


def _advisory_choice(specs: list[dict], d: Path, cfg: Config) -> tuple[list[dict], str]:
    """:func:`_select_advisory`'s choice, writing nothing: the specs that run, and the lapse
    the decorrelation note records when vendor-complement fell back to a same-vendor leaf
    (``""`` when it did not, and always under the default selection)."""
    if cfg.advisory_selection.get("mode") != "vendor-complement" or not specs:
        return specs, ""
    builder_family = _resolved_builder_family(d)
    if builder_family:
        # A complement must declare a KNOWN family that differs — a leaf with a blank/absent
        # `family` is an unknown vendor (possibly the builder's own), never a guaranteed
        # complement, so it falls through to the same-vendor §6 note rather than masquerading
        # as decorrelated (a #64 config never had to set `family`) — unless its argv is a shape
        # the harness confines: that one runs Claude Code, as a claude leaf (#936).
        complement = next(
            (s for s in specs
             if (fam := s.get("family", "").strip().lower() or (
                 "" if _unconfinable_argv([str(w) for w in s.get("argv", [])]) else "claude"))
             and fam != builder_family.lower()),
            None)
        if complement is not None:
            return [complement], ""
        reason = (f"the builder ran family '{builder_family}' and no configured advisory "
                  "declares a different (non-empty) family")
    else:
        reason = "the builder family that ran is unknown (no loop-telemetry.json)"
    chosen = specs[0]
    return [chosen], (
        f"advisory reviewer '{chosen.get('id') or 'advisory'}' could not be decorrelated "
        f"from the builder — {reason}; it ran same-vendor. Confirm the review's "
        "independence by hand, or add a different-`family` [[leaves.advisory]] entry.")


def run_advisory_leaves(d: Path, cfg: Config, *, only_missing: bool = False) -> None:
    """Run each configured advisory reviewer that applies (issue #64), after the
    advisory-selection policy narrows the list (issue #200). Each writes
    check-advisory-<id>.md; failures degrade to a §6 NEEDS-HUMAN placeholder, never crash
    the cycle (advisory, like the main reviewer).

    ``only_missing`` (#369) is the CHECKED-resume mode: a leaf whose artifact exists, or
    whose error log is SETTLED (``state.leaf_ran_and_failed``), is skipped — so a leaf the
    interrupted BUILT beat never reached, or left mid-retry with an unfinished record
    (#540), is run (a leaf that ran and spent its attempts left a settled error log +
    placeholder, #138, and is not re-run). The selection policy is re-applied FIRST — under
    ``vendor-complement`` (#200) only one of the pool runs, so an unselected leaf's
    absent artifact is legitimate, never "missing"; filtering the pool by absence
    before selecting would instead promote an excluded leaf. On an uninterrupted
    bundle every selected leaf's artifact exists, so this mode is a no-op."""
    applicable = [spec for spec in cfg.advisory_leaves if _advisory_applies(spec, d)]
    for spec in _select_advisory(applicable, d, cfg):
        leaf_id = spec.get("id") or "advisory"
        if only_missing and _advisory_done(d, leaf_id):
            continue
        _run_advisory(d, cfg, spec, leaf_id, _advisory_leaf(spec, "advisory", leaf_id))


def _advisory_done(d: Path, leaf_id: str) -> bool:
    """The CHECKED-resume skip (#369): the leaf filed its artifact, or ran and SPENT its
    attempts (a SETTLED error log, #138/#540)."""
    return (advisory_artifact(d, leaf_id).exists()
            or state.leaf_ran_and_failed(advisory_error_log(d, leaf_id)))


def _run_advisory(d: Path, cfg: Config, spec: dict, leaf_id: str, leaf: LeafConfig) -> None:
    """One selected advisory leaf, run to its artifact or §6 placeholder."""
    if leaf.mode == "command":
        _run_advisory_sandboxed(d, cfg, leaf, spec, leaf_id)
    else:
        _stub_advisory(d, spec, leaf_id)


class _CheckJob(NamedTuple):
    """One Check leaf as the concurrent pool runs it (#1043): its id (the artifact's, and the
    ``[<id>] `` its terminal lines start with), the leaf it spawns, and the call that runs it
    to its artifact or §6 placeholder."""
    leaf_id: str
    leaf: LeafConfig
    run: Callable[[], None]


def _configured_width(cfg: Config) -> int:
    """``[driver].check_leaf_concurrency`` as a width (#1043): ``0`` every Check leaf at once,
    ``1`` one after another (the default), ``k`` at most ``k`` — read through the rule
    ``Config.load`` applies, so a value set on a constructed Config is held to it too."""
    return check_leaf_concurrency_value(getattr(cfg, "check_leaf_concurrency", 1), note=False)


def _check_width(cfg: Config, n: int, advisory_ids: list[str]) -> tuple[int, str]:
    """How many of a round's ``n`` Check leaves may run at once (#1043) and, when
    ``[driver].check_leaf_concurrency`` asks for more than one but the round must run one at
    a time anyway, why (``""`` otherwise).

    The knob's width (``0`` = all ``n``), never more than ``n``, and 1 — today's order —
    whenever concurrency cannot keep each leaf's account its own:

    * an INTERACTIVE reviewer (``[leaves.reviewer] interactive = true``) inherits the
      terminal and never reaches :func:`progress.run_with_heartbeat`, so neither the cancel
      path nor the line prefix can reach it. Config alone decides this, so it holds for every
      round, a resumed one that does not run the reviewer included;
    * two advisory leaves with one id (``advisory_ids``) share one artifact, error log and
      memory log (:func:`advisory_artifact`), and each run starts by unlinking that log — run
      one after another, the last one's account wins, as it always has.

    One rule for both of its readers. The runner (:func:`run_check_leaves`) asks it of a
    round's selected leaves. ``pdca doctor``'s memory budget asks it of the leaves that
    pdca.toml lets some round run side by side, one per id, with a leaf that never runs
    beside another leaf already left out (``doctor._check_leaf_budget``). So the doctor
    budgets the widest round the runner can run, a resumed one included, and prints no row
    for a setup whose every round runs one leaf at a time."""
    asked = _configured_width(cfg)
    width = n if asked == 0 else min(asked, n)
    if width <= 1:
        return width, ""
    if cfg.reviewer.interactive:
        return 1, "the reviewer runs interactively ([leaves.reviewer] interactive = true)"
    if dupes := sorted({i for i in advisory_ids if advisory_ids.count(i) > 1}):
        return 1, (f"more than one advisory leaf has the id "
                   f"{', '.join(repr(i) for i in dupes)} (one artifact and error log between "
                   "them)")
    return width, ""


def _advisory_picks(d: Path, cfg: Config, *,
                    only_missing: bool) -> tuple[list[tuple[str, dict]], str]:
    """The advisory leaves a round runs, as ``(id, spec)`` in configured order, and the lapse
    its selection records (:func:`_advisory_choice`): the ``when`` filter and the selection
    policy applied as :func:`run_advisory_leaves` applies them, but writing nothing, so a
    round counted here and then run one at a time, or never started, has filed no record
    ahead of its leaves. ``only_missing`` is the CHECKED-resume skip (:func:`_advisory_done`),
    applied after the selection, as there."""
    applicable = [spec for spec in cfg.advisory_leaves if _advisory_applies(spec, d)]
    chosen, lapse = _advisory_choice(applicable, d, cfg)
    picks = [(spec.get("id") or "advisory", spec) for spec in chosen]
    if only_missing:
        picks = [(leaf_id, spec) for leaf_id, spec in picks if not _advisory_done(d, leaf_id)]
    return picks, lapse


def run_check_leaves(d: Path, cfg: Config, *, resume: bool = False,
                     before_advisory: Callable[[], None] | None = None) -> None:
    """Check's model leaves for a normal bundle (#1043): the reviewer (:func:`run_review`),
    then every selected advisory leaf (:func:`run_advisory_leaves`) — one after another, or
    on a bounded pool of threads when ``[driver].check_leaf_concurrency`` allows.

    ``resume`` is the CHECKED recovery (#369): the reviewer only if :func:`review_never_ran`,
    the advisory leaves ``only_missing``. ``before_advisory`` is called once, before the
    advisory leaves start, iff any are configured — the driver's progress line.

    One after another — width 1, the default, or a round :func:`_check_width` keeps at 1 —
    is today's path itself: the same two calls, in the same order, so its order, output,
    spawn rules and selection record are unchanged byte for byte, and a caller or test that
    stands in for either call still does. Counting a round's leaves reads its selection
    without filing it (:func:`_advisory_picks`), so a round that then runs one at a time
    files it where it always has: after the reviewer, as its advisory leaves start.

    At a width above 1 the leaves run in :func:`_run_pooled`. Each reads the same frozen
    inputs into its own sandbox and writes only its own artifact and logs, so concurrency
    changes timing, never outcomes."""
    review_due = not resume or review_never_ran(d)
    if _configured_width(cfg) != 1:
        picks, lapse = (_advisory_picks(d, cfg, only_missing=resume)
                        if cfg.advisory_leaves else ([], ""))
        width, why = _check_width(cfg, int(review_due) + len(picks),
                                  [leaf_id for leaf_id, _spec in picks])
        if width > 1:
            if cfg.advisory_leaves and before_advisory is not None:
                before_advisory()
            _run_pooled(d, cfg, _check_jobs(d, cfg, review_due, picks, lapse), width)
            return
        if why:
            print(f"leaves: {d.name} — {why}, so this round's Check leaves run one at a "
                  "time", file=sys.stderr)
    if review_due:
        run_review(d, cfg)
    if cfg.advisory_leaves:
        if before_advisory is not None:
            before_advisory()
        run_advisory_leaves(d, cfg, only_missing=resume)


def _check_jobs(d: Path, cfg: Config, review_due: bool, picks: list[tuple[str, dict]],
                lapse: str) -> list[_CheckJob]:
    """A concurrent round's leaves as jobs, in today's order: the reviewer when it is due,
    then each picked advisory leaf (:func:`_run_picked_advisory`)."""
    jobs = ([_CheckJob("reviewer", cfg.reviewer, functools.partial(run_review, d, cfg))]
            if review_due else [])
    for leaf_id, spec in picks:
        leaf = _advisory_leaf(spec, "advisory", leaf_id)
        jobs.append(_CheckJob(leaf_id, leaf, functools.partial(
            _run_picked_advisory, d, cfg, spec, leaf_id, leaf, lapse)))
    return jobs


def _run_picked_advisory(d: Path, cfg: Config, spec: dict, leaf_id: str, leaf: LeafConfig,
                         lapse: str) -> None:
    """One advisory leaf of a concurrent round (#1043). Under vendor-complement the round
    selected this leaf alone, and the selection's record (:func:`_file_selection`) says the
    review ran same-vendor when it had to fall back. So that record is filed once the review
    has run, to its artifact or §6 placeholder: a round cancelled before then — a sibling
    raised while this leaf was still resolving its target, say — claims no review it did not
    run, as a sequential round whose reviewer raised claims none. A prior attempt's record
    goes as the leaf starts, where the sequential path drops it, so none outlives this one."""
    _file_selection(d, cfg, "")
    _run_advisory(d, cfg, spec, leaf_id, leaf)
    _file_selection(d, cfg, lapse)


#: How long the thread waiting on the Check pool blocks in one wait before it looks again
#: (#1043): a bounded wait, which Ctrl-C on that thread can always interrupt.
_POOL_POLL = 0.5


def _run_pooled(d: Path, cfg: Config, jobs: list[_CheckJob], width: int) -> None:
    """Run ``jobs`` at most ``width`` at a time (#1043), each to its artifact or §6
    placeholder: ``width`` worker threads, each taking the next job from one queue.

    Everything the leaves share is settled first, on the calling thread: the rubric snapshot
    every reviewer prompt reads (``rubric.load`` writes it on first use) and the run's
    memory-bound decision (``_MEMORY_CAP_DECISION``: the run is bounded or not, once). Each
    leaf then runs in a copy of the caller's ``contextvars`` context (as ``flow`` runs a
    lane), on the caller's lane slot (``lane.current()``, by which ``worktree.path`` resolves
    the tree a leaf grounds on), inside a :func:`progress.cancel_scope`.

    One lock guards the queue, the count of leaves taken and not yet unwound (``running``)
    and the exceptions raised. A worker takes a job, and counts it, only while the round's
    cancel event is clear. A leaf that raises records its exception, sets the event and is
    uncounted, all in one hold of that lock. So no leaf starts once a sibling has raised,
    however late this thread notices, and the round is never seen as over before the
    exception is recorded. Ctrl-C on this thread (the driver's own when ``lanes = 1``) sets
    the same event. A leaf still running then kills its process group and unwinds
    unsettled, a leaf that finished keeps its artifact, and a job never taken never
    starts, so the next ``advance`` re-runs exactly the leaves that did not finish (#369).
    The first exception propagates once every leaf taken has unwound.

    What this thread waits for is ``running`` reaching 0, never a worker it started. So
    Ctrl-C can land anywhere, while a worker starts too, and the wait still covers every
    leaf a worker took: a worker counts its leaf itself, as it takes it, under the lock
    the count is read under. Nor is it a ``Thread.join``: on Python 3.12 a Ctrl-C that
    interrupts a join marks the thread it was waiting on as stopped while that thread
    still runs (``threading``'s bpo-45274 handler), so a later join returns at once. A
    worker with no leaf left ends at its next look at the queue."""
    rubric_mod.load(d, cfg)
    for job in jobs:
        if job.leaf.mode == "command":
            _memory_cap_prefix(job.leaf, cfg)
    print(f"leaves: {d.name} — running {len(jobs)} Check leaves, {width} at a time: "
          + ", ".join(j.leaf_id for j in jobs), file=sys.stderr, flush=True)
    cancel = threading.Event()
    slot = lane.current()
    lock = threading.Lock()
    changed = threading.Condition(lock)  # notified as each leaf taken has unwound
    # One context copy per job, taken here on the caller's thread: a context is entered by
    # one thread at a time.
    queue = deque((job, contextvars.copy_context()) for job in jobs)
    running = 0
    raised: list[BaseException] = []

    def worker() -> None:
        nonlocal running
        lane.set_current(slot)  # as `flow.run_slot` pins its worker, before anything runs
        while True:
            with lock:
                if cancel.is_set() or not queue:
                    return
                job, ctx = queue.popleft()
                running += 1
            failure: BaseException | None = None
            try:
                ctx.run(_run_check_job, job, cancel)
            except progress.Cancelled:
                pass  # the round was cancelled under it: it unwound unsettled
            except BaseException as exc:  # re-raised on the calling thread, below
                failure = exc
            with changed:
                if failure is not None:
                    raised.append(failure)
                    cancel.set()
                running -= 1
                changed.notify_all()

    workers = [threading.Thread(target=worker, name=f"pdca-check-{d.name}-{n}")
               for n in range(width)]
    try:
        for t in workers:
            t.start()
        with changed:
            while running or (queue and not cancel.is_set()):
                changed.wait(_POOL_POLL)
    except BaseException:
        # Ctrl-C here, or a worker that would not start: stop the round, then wait for every
        # leaf a worker took. A worker counts its leaf as it takes it, under the lock the
        # count is read under here, so a leaf taken just before the event was set is waited
        # for, and none is taken after.
        cancel.set()
        with changed:
            while running:
                changed.wait(_POOL_POLL)
        raise
    if raised:
        raise raised[0]


def _run_check_job(job: _CheckJob, cancel: threading.Event) -> None:
    """One pooled Check leaf: its terminal lines start with ``[<id>] ``, and its spawns
    answer ``cancel`` (:func:`progress.cancel_scope`)."""
    with progress.cancel_scope(cancel, prefix=f"[{job.leaf_id}] "):
        job.run()


def _run_advisory_sandboxed(d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
    """Run one advisory leaf in a temp dir holding ONLY the reviewer inputs (the same
    independence sandbox as the main reviewer), grounding on $PDCA_TARGET (#75)."""
    with tempfile.TemporaryDirectory(prefix="pdca-advisory-") as tmp:
        sandbox = Path(tmp)
        for name in REVIEWER_INPUTS:
            if (d / name).exists():
                shutil.copy2(d / name, sandbox / name)
        _seed_sandbox_gate_logs(d, sandbox)   # see _run_review_sandboxed (#403)
        # Seed unconditionally: flag families need it to resolve `--agent` (#161);
        # for inline families it is harmless (role prompts only, never build-notes).
        _seed_sandbox_agents(cfg, sandbox)
        # …and the project's sandbox policy, which is likewise invisible from a temp cwd
        # (#261) — without it a loopback-socket runtime test can't bind, so it can never
        # earn an automated red→green at Check. Judged as the reviewer is (#936).
        error_log = advisory_error_log(d, leaf_id)

        def unavailable(reason: str, failure: str) -> None:
            _advisory_unavailable(d, leaf_id, reason, failure=failure, error_log=error_log)

        if (got := _confine_and_seed(cfg, leaf, sandbox, error_log, unavailable)) is None:
            return
        profile, flags = got
        # Same #419 shape as _run_review_sandboxed: a bundle with a patch gets a
        # disposable git-self-contained copy inside the sandbox (the lane worktree's git
        # metadata is read-only to the leaf, so stash/unstash could never run there);
        # the grounding grant is withheld for the sandbox-local copy.
        target = _reviewer_target(d, cfg)
        repo = _reviewer_repo(d, target, sandbox) if target is not None else None
        grounded = repo if repo is not None else target
        env = {"PDCA_TARGET": str(grounded)} if grounded else None
        extra = ([profile.grounding_flag, str(target)]
                 if repo is None and target and profile.grounding_flag else [])
        extra += flags   # see _run_review_sandboxed
        out = sandbox / f"check-advisory-{leaf_id}.md"
        # The same artifact owner as the main reviewer (#541) — one implementation, so a
        # dead attempt's residue cannot be filed as a live attempt's findings HERE either;
        # every failure still degrades to the §6 placeholder (advisory never crashes the
        # cycle), which is what `unavailable` writes. A sandbox that could not start is
        # filed as such (#934), on the probe's reading of the live attempt's stream.
        bash = _BashSandboxProbe()
        empty = "produced no artifact"
        _LeafHarvest(
            produced=out, dest=advisory_artifact(d, leaf_id),
            unavailable=unavailable,
            empty_reason=empty, explain=_sandbox_account(bash, empty),
        ).run(
            leaf, sandbox,
            _advisory_prompt(spec, leaf_id, rubric_mod.for_reviewer(d, cfg)),
            error_log=error_log,
            label=f"Advisory {leaf_id} {d.name}",
            status=lambda: progress.bundle_activity(sandbox, (out.name,)),
            stream_json=True, env=env, extra_argv=extra, cfg=cfg, on_event=bash,
            profile=profile)   # the pinned built-in one for a confined leaf (#936)


def _stub_advisory(d: Path, spec: dict, leaf_id: str) -> None:
    role = spec.get("role") or "correctness bugs + reuse/simplification cleanups"
    advisory_artifact(d, leaf_id).write_text(
        f"# Advisory review — {leaf_id} (stub)\n\nLens: {role}.\n\n"
        "- NEEDS-HUMAN — advisory code-review lens is a stub here; a real "
        f"`{leaf_id}` leaf (family/argv in [[leaves.advisory]]) reviews the patch and "
        "lists findings. The human adjudicates at sign-off.\n"
        f"\n{assemble.LEAF_COMPLETE_TRAILER}\n",   # it finished (#541) — see `_stub_review`
        encoding="utf-8")


def _advisory_unavailable(d: Path, leaf_id: str, reason: str, *,
                          failure: str = _FAIL_SUBSTANTIVE,
                          error_log: Path | None = None) -> None:
    print(f"leaves: {d.name} — advisory '{leaf_id}' unavailable ({reason})", file=sys.stderr)
    advisory_artifact(d, leaf_id).write_text(
        f"# Advisory review — {leaf_id} — NOT COMPLETED\n\n"
        + _unavailable_classification(failure, error_log)
        # Defined in `assemble`, which recognises this exact row as no verdict (#409).
        + "- NEEDS-HUMAN — "
        + assemble.ADVISORY_UNAVAILABLE_FINDING.format(leaf=leaf_id, reason=reason) + "\n",
        encoding="utf-8")


# ----------------------------------------------------------------------------
# Plan-beat advisory reviewers (issue #301) — antagonists of the BRIEF, mirroring the
# Check advisory machinery (#64/#200) at Plan: right after the planner writes brief.md,
# each configured [[leaves.plan_advisory]] leaf reviews the PLAN (brief + notes +
# sources — no patch, no gates), writes plan-advisory-<id>.md, the planner gets ONE
# bounded revision pass over the findings, and a per-bundle BENEFIT record
# (plan-advisory-benefit.json: brief hash before/after, revised?, finding count) captures
# whether the review changed anything — the raw signal Act needs to judge whether plan
# reviews pay off. Opt-in; an empty list leaves the Plan beat untouched.
# ----------------------------------------------------------------------------
PLAN_ADVISORY_INPUTS = ["brief.md", "notes.json"]  # + the sources/ dir, copied whole
PLAN_ADVISORY_BENEFIT = "plan-advisory-benefit.json"


def plan_advisory_artifact(d: Path, leaf_id: str) -> Path:
    """The artifact a plan-advisory leaf writes. A distinct prefix from
    ``check-advisory-*`` — the Check-side globs (assemble §5, archive) must not
    pick these up as patch reviews."""
    return d / f"plan-advisory-{leaf_id}.md"


def _plan_advisory_prompt(spec: dict, leaf_id: str) -> str:
    role = spec.get("role") or ("refute the brief: wrong root cause, untestable success "
                                "criterion, hidden scope")
    return (
        f"You are an ADVISORY plan reviewer — an antagonist of the BRIEF, lens: {role}. "
        "You have ONLY brief.md, notes.json and the sources/ dir here (no patch exists "
        "yet); ground every claim about the code on the target source at $PDCA_TARGET, "
        "never other checkouts. Attack the plan, not the prose: does the stated defect "
        "match the tracker thread in notes.json/sources (wrong root-cause framing?); is "
        "the success criterion something a gate or reviewer can actually verify, or "
        "vibes; is the scope one logical fix or a hidden second change; do the repo + "
        "branch target and any `Depends on` ids resolve (if dependency-state.json is "
        "present it lists each declared prerequisite bundle's existence and state — "
        "judge the declarations against it); did the brief ignore a "
        "load-bearing comment in the thread. "
        f"Write plan-advisory-{leaf_id}.md: a short list of findings, each a Markdown "
        "bullet prefixed '- NEEDS-HUMAN — ' with the evidence (a brief line, a thread "
        "quote, a path:line). You are ADVISORY — you never gate, and you never edit "
        "brief.md yourself. \"Could not fault the brief after a real attempt\" is an "
        "acceptable strong answer — say so explicitly. "
        # #526: the fallback, its trigger and the disclosure are all prompt TEXT — a
        # condition the model cannot see cannot gate anything, and a healthy run must
        # never be told to claim Bash was down.
        "Write the file into your current directory; the Write tool works even when Bash "
        "does not. If Bash does not work in this run — every command fails before it "
        "starts, e.g. with an `apply-seccomp:` or `bwrap:` error, because the sandbox "
        "cannot start on this host — do not stop: finish the review with Read, Grep and "
        f"Glob, create plan-advisory-{leaf_id}.md with the Write tool, and make its first "
        "line say that Bash was unavailable in this run. Do not add that line when Bash "
        "works."
        # #541: the closing instruction goes LAST, after everything else the prompt says.
        + _COMPLETION_INSTRUCTION.format(artifact=f"plan-advisory-{leaf_id}.md")
    )


def _plan_decorrelation_note(d: Path, msg: str) -> None:
    """The plan-side twin of :func:`_decorrelation_note` (#200/#301)."""
    plan_advisory_artifact(d, "decorrelation").write_text(
        "# Plan advisory — decorrelation\n\n- NEEDS-HUMAN — " + msg + "\n", encoding="utf-8")


def _select_plan_advisory(specs: list[dict], d: Path, cfg: Config) -> list[dict]:
    """The #200 selection policy anchored on the PLANNER family (issue #301).

    Pre-Do there is no builder telemetry, and the brief is the planner's artifact —
    "reviewer ≠ author" therefore keys on ``cfg.planner.family`` (static config, no
    telemetry needed). Unknown/empty planner family or no different-vendor leaf ⇒
    same-vendor fallback + a decorrelation note, mirroring the Check-side contract."""
    if cfg.plan_advisory_selection.get("mode") != "vendor-complement":
        return specs
    plan_advisory_artifact(d, "decorrelation").unlink(missing_ok=True)
    if not specs:
        return specs
    planner_family = (cfg.planner.family or "").strip().lower()
    if planner_family:
        complement = next(
            (s for s in specs
             if (fam := s.get("family", "").strip().lower()) and fam != planner_family),
            None)
        if complement is not None:
            return [complement]
        reason = (f"the planner runs family '{planner_family}' and no configured "
                  "plan-advisory declares a different (non-empty) family")
    else:
        reason = "the planner's family is not declared in [leaves.planner]"
    chosen = specs[0]
    _plan_decorrelation_note(
        d, f"plan reviewer '{chosen.get('id') or 'plan-advisory'}' could not be "
           f"decorrelated from the planner — {reason}; it ran same-vendor. Confirm the "
           "review's independence by hand, or add a different-`family` "
           "[[leaves.plan_advisory]] entry.")
    return [chosen]


def _brief_sha(d: Path) -> str:
    """sha256 of brief.md's bytes ("" if absent) — the before/after benefit signal."""
    bp = d / "brief.md"
    return hashlib.sha256(bp.read_bytes()).hexdigest() if bp.is_file() else ""


def _plan_findings(d: Path) -> int:
    """SUBSTANTIVE findings across this bundle's plan-advisory artifacts.

    Excluded: the decorrelation note (a selection lapse, not a brief finding) and any
    NOT-COMPLETED placeholder — its NEEDS-HUMAN line reports infrastructure, not the
    brief (#301 review round 3): counting it triggered a planner revision (and
    ``findings: 1`` telemetry) over a missing CLI or transient outage. Placeholders
    carry the machine-readable leaf-status marker (#278), the same signal §6 uses;
    they still fold into §6 for the human, they just never drive the revision pass."""
    return sum(sum(1 for line in text.splitlines()
                   if line.lstrip().startswith("- NEEDS-HUMAN"))
               for _leaf, status, text in _plan_advisory_outcomes(d)
               if not status)  # a placeholder, not a review


def _plan_not_completed(d: Path) -> dict[str, str]:
    """``{leaf id: leaf status}`` for each plan-advisory leaf of this bundle that did NOT
    deliver a review — its artifact is a placeholder (#526).

    ``findings: 0`` reads the same whether a leaf reviewed the brief and found nothing,
    or never reviewed it at all: a placeholder's NEEDS-HUMAN line is excluded from the
    count. This is what tells them apart, and the status says why — ``sandbox-empty``
    is the environment, ``human-empty`` is the leaf."""
    return {leaf: status for leaf, status, _text in _plan_advisory_outcomes(d) if status}


def _plan_advisory_outcomes(d: Path):
    """Each plan-advisory leaf's artifact in this bundle, as ``(leaf id, leaf status,
    text)`` — the status is ``""`` for a delivered review (#278).

    The one walk :func:`_plan_findings` and :func:`_plan_not_completed` share, so what
    counts as a leaf's artifact (the decorrelation note is a selection lapse, not a leaf
    outcome) and what counts as a placeholder cannot drift between the finding count
    and the completion record."""
    for p in sorted(d.glob("plan-advisory-*.md")):
        if p.name == "plan-advisory-decorrelation.md":
            continue
        text = p.read_text(encoding="utf-8")
        yield (p.name.removeprefix("plan-advisory-").removesuffix(".md"),
               assemble.leaf_status(text), text)


def _run_plan_advisory_leaves(d: Path, cfg: Config) -> list[str]:
    """Run the applicable plan-advisory leaves for one briefed bundle; return the leaf
    ids that ran. Artifacts only — the revision + benefit record are the caller's."""
    applicable = [s for s in cfg.plan_advisory_leaves if _advisory_applies(s, d)]
    ran: list[str] = []
    for spec in _select_plan_advisory(applicable, d, cfg):
        leaf_id = spec.get("id") or "plan-advisory"
        leaf = _advisory_leaf(spec, "plan_advisory", leaf_id)
        if leaf.mode == "command":
            _run_plan_advisory_sandboxed(d, cfg, leaf, spec, leaf_id)
        else:
            _stub_plan_advisory(d, spec, leaf_id)
        ran.append(leaf_id)
    return ran


def _dependency_manifest(d: Path, cfg: Config) -> dict:
    """``{dep id: {declared, exists, state}}`` for the brief's declared prerequisites
    (#301 review round 5). The review sandbox holds only the plan inputs and
    ``$PDCA_TARGET`` is the target repository — without this, the reviewer cannot
    judge the ``Depends on`` / ``Depends on (merged)`` / ``Stacks on`` declarations it
    is explicitly told to validate. ``find_bundle`` resolves archived copies too."""
    bp = d / "brief.md"
    out: dict[str, dict] = {}
    for kind, ids in (("Depends on", brief.depends_on(bp)),
                      ("Depends on (merged)", brief.depends_on_merged(bp)),
                      ("Stacks on", brief.stacks_on(bp))):
        for dep in ids:
            b = cfg.find_bundle(dep)
            out[dep] = {"declared": kind, "exists": b.is_dir(),
                        "state": state.state(b) if b.is_dir() else None}
    return out


@contextlib.contextmanager
def _plan_fallback_target(d: Path, cfg: Config):
    """A DISPOSABLE grounding checkout when the brief's exact base cannot be
    materialized (#301 review rounds 7/8): a temp DETACHED worktree at the resolved
    primary's HEAD, removed after the review.

    Never the lane worktree :func:`_reviewer_target` prefers (round 7) — pre-Do it
    holds whatever its LAST user left there (another bundle's patch, or this
    bundle's prior attempt after an iterate-to-Plan), and the antagonist would
    fault the new brief against the wrong source. And never the primary checkout
    itself (round 8): the family grounding flag is read/WRITE for codex
    (``--add-dir``), so exposing the operator's working tree would let a reviewer
    command mutate their uncommitted work despite the read-only contract. HEAD may
    lag the brief's intended base — a loosely-grounded review still beats none
    (advisory, never a gate). Unresolvable/non-git target or a failed add ⇒ ``None``
    (the review grounds on the plan inputs alone)."""
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    try:
        repo_spec, _base, _slug = publish._resolve_target(d)
        primary = publish._checkout_path(cfg, repo_spec) if repo_spec else None
    except Exception:  # noqa: BLE001 — grounding is best-effort, never fatal
        primary = None
    if primary is None or not (primary / ".git").exists():
        yield None
        return
    tmp = tempfile.mkdtemp(prefix="pdca-plan-target-")
    pinned = Path(tmp) / "target"
    if worktree._git(primary, "worktree", "add", "--detach", str(pinned), "HEAD") != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        yield None
        return
    try:
        yield pinned
    finally:
        if worktree._git(primary, "worktree", "remove", "--force", str(pinned)) != 0:
            shutil.rmtree(pinned, ignore_errors=True)
            worktree._git(primary, "worktree", "prune")
        shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def _pinned_plan_target(d: Path, cfg: Config):
    """A read-only checkout PINNED to the brief's resolved base ref, for grounding the
    plan review (#301 review round 2).

    Pre-Do there is no per-cycle worktree the review may trust, so this materializes
    a temp DETACHED worktree at the exact ``base_ref`` the brief resolves to (the
    drift.py pattern), removed after the review. Unresolvable target / failed add ⇒
    :func:`_plan_fallback_target` — a disposable detached tree at the primary's
    HEAD, deliberately neither :func:`_reviewer_target`'s lane worktree (another
    bundle's patched content, round 7) nor the writable primary checkout itself
    (round 8). A loosely-grounded review still beats none — advisory, never a
    gate."""
    tgt = worktree._target(d, cfg)
    if tgt is None:
        with _plan_fallback_target(d, cfg) as fb:
            yield fb
        return
    primary, base_ref = tgt
    worktree._git(primary, "fetch", cfg.base_remote)  # best-effort refresh of the base
    if base_ref.startswith("origin/") and cfg.base_remote != "origin":
        # A stacked base lives on origin (#123): with base_remote = "upstream", fetching
        # only it leaves origin/<parent-branch> stale/absent, the worktree add fails and
        # the review silently grounds on the sibling checkout instead of the stacked
        # base (#301 review round 4). Mirror worktree.ensure's dual fetch.
        worktree._git(primary, "fetch", "origin")
    tmp = tempfile.mkdtemp(prefix="pdca-plan-target-")
    pinned = Path(tmp) / "target"
    if worktree._git(primary, "worktree", "add", "--detach", str(pinned), base_ref) != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        with _plan_fallback_target(d, cfg) as fb:
            yield fb
        return
    try:
        yield pinned
    finally:
        if worktree._git(primary, "worktree", "remove", "--force", str(pinned)) != 0:
            shutil.rmtree(pinned, ignore_errors=True)
            worktree._git(primary, "worktree", "prune")
        shutil.rmtree(tmp, ignore_errors=True)


# The vendor sandbox's OWN startup errors (issue #526), keyed on the prefix its helper
# programs print — never on what the leaf says about them. Observed (claude-code 2.1.277,
# a host with `kernel.apparmor_restrict_unprivileged_userns = 1`): the CLI exits 0 and
# every Bash tool_result reads `Exit code 1\napply-seccomp: write /proc/self/setgroups
# (nested userns is capability-restricted; caller must provide CAP_SYS_ADMIN): Permission
# denied` — the command itself never started. `apply-seccomp:` is the sandbox's
# seccomp/userns helper (the binary carries `apply-seccomp: write /proc/self/uid_map`,
# `…: unshare(CLONE_NEWUSER)`, `…: prctl(PR_SET_SECCOMP)` and kin); `bwrap:` is
# bubblewrap's own prefix for the same failure one layer out. It must be the WHOLE result
# (#934): the vendor's optional `Exit code N` line, then that one helper line, then at most
# a newline. A sandbox that cannot start fails before the command does, so there is no
# other output; a `bwrap:` line anywhere else — a grep hit, a cat of this very file, a
# project's own test that runs bubblewrap and fails among other output — is the command's,
# not the sandbox failing. (template/tests/fixtures/README.md pins the observed bytes.)
_SANDBOX_HELPER_ERROR_RE = re.compile(
    r"\A(?:Exit code \d+\n)?((?:apply-seccomp|bwrap): [^\n]+)\n?\Z")
# The CLI's own refusal to start, the other face of `failIfUnavailable` (#526). Observed
# (2.1.277, bubblewrap absent): exit 1, stderr `Error: sandbox required but unavailable:
# sandbox is enabled but dependencies are missing: bubblewrap (bwrap) not installed · …`,
# and a `result` event whose `errors` say `Sandbox required but unavailable: …`. `Sandbox
# Error:` is its message when the sandbox fails to initialise at startup (read out of the
# binary: `❌ Sandbox Error: ${…}` then exit 1 — not observed on a host). The phrase must
# OPEN a line (#934), after at most leading whitespace, `Error: ` or `❌ `: each is a line
# the CLI writes itself, so a line that only QUOTES the phrase mid-sentence — a hook's or a
# test's output, this repo's own fixtures — is not the CLI refusing. The stream channel
# lands the same way: the harness renders the `result` event's report on its own line under
# `progress._TERMINAL_REPORT_HEADER` (progress.py:402), and its `errors` entry leads with
# the phrase. But that line is the LEAF's own closing text when the event has no `errors`
# (`progress._claude_result_texts`), so no anchor can say whose line it is: the output is
# read only for a run whose stream shows no turn at all (`_sandbox_account`).
_SANDBOX_REFUSAL_RE = re.compile(
    r"^[ \t]*(?:Error: |❌ )?(?:[Ss]andbox required but unavailable|Sandbox Error:).*$",
    re.MULTILINE)
_EVIDENCE_MAX = 300  # one line of evidence in a placeholder, not a transcript


def _evidence_line(text: str) -> str:
    """One vendor error line, fit to quote inside a placeholder or a note: whitespace
    flattened, bounded, and unable to pose as markup the harness reads back (a
    ``<!--`` marker, a closing backtick)."""
    flat = " ".join(text.split()).replace("`", "'").replace("<!--", "<! --")
    return flat if len(flat) <= _EVIDENCE_MAX else flat[:_EVIDENCE_MAX] + " …"


def _tool_result_text(content) -> str:
    """The text of a claude ``tool_result`` block: a plain string, or text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


class _BashSandboxProbe:
    """Watches a claude leaf's stream (the ``on_event`` hook of :func:`_invoke`) for one
    fact (issue #526): did any Bash call the leaf made actually run, or did every one
    fail inside the vendor sandbox's own startup?

    On a host that denies what the sandbox needs, the CLI exits 0 and says nothing
    anywhere a caller looks; the leaf's closing text is only its own paraphrase. The
    tool results are the vendor's evidence, so they are what is read. Each result is
    matched to its call by the ``tool_use`` id, so a Read or Grep result never counts
    as a Bash one.

    It also counts ``turns`` (#934): the stream's ``assistant`` events — the model's
    replies, every tool call among them, and any API error the CLI reports in place of
    one. The CLI refuses to start without its sandbox before it asks the model anything
    (``tests/fixtures/claude_sandbox_refused.stream.jsonl``: one ``result``, ``num_turns:
    0``), so a run with a turn was not refused, and its failed output may hold the leaf's
    own words.

    It holds ONE attempt's calls: :func:`_invoke_leaf_resilient` calls :meth:`reset` on
    its ``on_event`` hook before each attempt (#934)."""

    def __init__(self) -> None:
        self._bash_ids: set[str] = set()
        self.turns = 0               # `assistant` events: the CLI got past its startup
        self.ran = 0                 # Bash results that were NOT errors
        self.errors: list[str] = []  # the text of every Bash result that was one

    def reset(self) -> None:
        """Forget the calls so far (#934). A retry re-invokes the whole leaf from scratch,
        so what an earlier, dead attempt's Bash did says nothing about the sandbox the next
        attempt got: kept, a call that ran hid a later attempt's dead sandbox, a dead call
        condemned a later attempt that never tried Bash, and a turn hid a later attempt's
        refusal."""
        self._bash_ids.clear()
        self.turns = 0
        self.ran = 0
        self.errors.clear()

    def __call__(self, ev: dict) -> None:
        if ev.get("type") == "assistant":
            self.turns += 1
        message = ev.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if (ev.get("type") == "assistant" and block.get("type") == "tool_use"
                    and block.get("name") == "Bash" and isinstance(block.get("id"), str)):
                self._bash_ids.add(block["id"])
            elif (ev.get("type") == "user" and block.get("type") == "tool_result"
                    and block.get("tool_use_id") in self._bash_ids):
                if block.get("is_error"):
                    self.errors.append(_tool_result_text(block.get("content")))
                else:
                    self.ran += 1

    def sandbox_start_failure(self) -> str:
        """The vendor's startup error, iff the leaf made Bash calls and EVERY one failed
        with it; else ``""``. One call that ran means the sandbox started; one failure
        whose whole result is not the vendor's startup error means something else went
        wrong. Either way this is not a sandbox that could not start, and the run keeps the
        class it has today."""
        if self.ran or not self.errors:
            return ""
        hits = [_SANDBOX_HELPER_ERROR_RE.search(text) for text in self.errors]
        return _evidence_line(hits[0].group(1)) if all(hits) else ""


def _sandbox_refusal(output: str) -> str:
    """The CLI's own "sandbox required but unavailable" line in a failed leaf's captured
    output (its stderr tail, plus the stream report #506 retains), or ``""``."""
    m = _SANDBOX_REFUSAL_RE.search(output or "")
    return _evidence_line(m.group(0)) if m else ""


def _sandbox_account(bash: _BashSandboxProbe, empty_reason: str
                     ) -> Callable[[Exception | None], tuple[str, str] | None]:
    """#526's reading of a run that filed nothing, as a :class:`_LeafHarvest` ``explain``:
    a vendor sandbox that could not start is ``sandbox-empty`` infra, on the vendor's own
    evidence. ``None`` keeps the generic account. ``bash`` must be the run's ``on_event``,
    so it holds the live attempt's calls only (:meth:`_BashSandboxProbe.reset`).
    ``empty_reason`` is the site's own words for a run that exited 0 and wrote nothing —
    the same string it gives :class:`_LeafHarvest`, so it has no default to fall back on.

    ONE reading for every site that spawns a sandboxed leaf (#934): the plan reviewer, where
    #526 found it, the Check reviewer and each Check advisory leaf.

    * Every Bash call dead in the sandbox's own startup is ``sandbox-empty`` however the
      CLI exited — it can exit non-zero after each command it tried was refused (Ubuntu
      24.04's AppArmor userns restriction).
    * Past that, a failed run that took a turn is not a refusal
      (:attr:`_BashSandboxProbe.turns`): the CLI refuses before it asks the model
      anything, so a run with any Bash result — any tool call at all, or only text — was
      not refused, whatever its output says. That output can be the leaf's own words: the
      stream report renders a ``result`` event's text on its own line, and the leaf
      writes that text (``progress._claude_result_texts``).
    * Only then is the failed run's output read, for the CLI's own refusal line
      (:data:`_SANDBOX_REFUSAL_RE`). A command that never launched (``startup``) has no
      such output to read."""
    def account(err: Exception | None) -> tuple[str, str] | None:
        dead = bash.sandbox_start_failure()
        if err is None:
            if dead:
                return (f"{empty_reason}; every Bash call it made failed before running, "
                        f"because the vendor sandbox could not start: {dead}", _FAIL_SANDBOX)
            return None
        if dead:
            return ("the leaf failed, and every Bash call it made failed before running, "
                    f"because the vendor sandbox could not start: {dead}", _FAIL_SANDBOX)
        # A Bash result counts only after its own call (`_bash_ids`), and every call rides
        # in an `assistant` event, so `ran`/`errors` imply a turn: this one test is "any
        # Bash result" and "any other turn" both.
        if bash.turns:
            return None
        refusal = (_sandbox_refusal(getattr(err, "output", ""))
                   if _failure_class(err) != _FAIL_STARTUP else "")
        if refusal:  # the CLI refused to start without its sandbox
            return ("the vendor sandbox could not start, so the CLI refused to "
                    f"run: {refusal}", _FAIL_SANDBOX)
        return None
    return account


def _run_plan_advisory_sandboxed(d: Path, cfg: Config, leaf: LeafConfig, spec: dict,
                                 leaf_id: str) -> None:
    """One plan-advisory leaf in a temp dir holding ONLY the plan inputs (the reviewer
    independence sandbox, minus patch/gates), grounding on $PDCA_TARGET — a checkout
    pinned to the brief's resolved base (#301 review round 2).

    The outcome it files must be what happened to the leaf (#526). A vendor sandbox that
    could not start on this host — the CLI refusing outright, or every Bash call dying
    in the sandbox's own startup while the CLI exits 0 — is filed as ``sandbox-empty``
    infra, on the vendor's own evidence, never as a substantive empty result. A review
    the leaf still delivered without Bash is kept, with a note that Bash was down."""
    with tempfile.TemporaryDirectory(prefix="pdca-plan-advisory-") as tmp, \
            _pinned_plan_target(d, cfg) as target:
        sandbox = Path(tmp)
        for name in PLAN_ADVISORY_INPUTS:
            if (d / name).exists():
                shutil.copy2(d / name, sandbox / name)
        if (d / "sources").is_dir():
            shutil.copytree(d / "sources", sandbox / "sources")
        manifest = _dependency_manifest(d, cfg)
        if manifest:
            (sandbox / "dependency-state.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        profile = cfg.profile(leaf)
        _seed_sandbox_agents(cfg, sandbox)
        # DELIBERATELY no _seed_sandbox_settings / _sandbox_argv here (#301 review
        # round 6): those carry the CHECK-leaf sandbox grants ([leaves.sandbox]
        # network_access / unsandboxed_commands / seeded network keys) an operator
        # opted into for Docker-backed gates and the reviewer's prior-art fetch. A
        # plan review needs none of that — it reads the brief, notes/sources and the
        # pinned read-only target — so the leaf gets a MINIMAL fail-closed sandbox
        # instead (#301 review round 8): _seed_plan_sandbox_settings turns the vendor
        # sandbox ON with none of those grants (claude's sandbox.enabled defaults
        # FALSE, so seeding nothing left a Bash-capable reviewer unconfined), and the
        # confinement flag rides exactly iff the seed landed (#290). The pinned target
        # and this bundle are read-only to the leaf's file tools (#526): Write is its
        # way to deliver when Bash is dead, and must not become a way to edit either.
        seeded = _seed_plan_sandbox_settings(
            sandbox, profile, read_only=(d,) + ((target,) if target else ()))
        env = {"PDCA_TARGET": str(target)} if target else None
        extra = ([profile.grounding_flag, str(target)]
                 if target and profile.grounding_flag else [])
        if seeded:
            extra += list(profile.settings_scope_argv)
        out = sandbox / f"plan-advisory-{leaf_id}.md"
        error_log = d / f"plan-advisory-{leaf_id}.error.log"
        bash = _BashSandboxProbe()
        # The third site on the SAME artifact owner (#541): the plan reviewer's sandbox is
        # no different, so a dead attempt's residue must not be filed as the brief's review
        # here either. A fix that landed at the two Check sites and not at this one is
        # exactly the shape this shared owner exists to make impossible. #526's sandbox
        # evidence rides in as `explain` — the one reading every sandboxed site shares
        # (#934), of the live attempt's calls alone, as is the note below.
        empty = "produced no artifact"
        filed = _LeafHarvest(
            produced=out, dest=plan_advisory_artifact(d, leaf_id),
            unavailable=lambda reason, failure: _plan_advisory_unavailable(
                d, leaf_id, reason, failure=failure, error_log=error_log),
            empty_reason=empty, explain=_sandbox_account(bash, empty),
        ).run(
            leaf, sandbox, _plan_advisory_prompt(spec, leaf_id),
            error_log=error_log,
            label=f"Plan advisory {leaf_id} {d.name}",
            status=lambda: progress.bundle_activity(sandbox, (out.name,)),
            stream_json=True, env=env, extra_argv=extra, cfg=cfg, on_event=bash)
        dead = bash.sandbox_start_failure() if filed else ""
        if dead:  # delivered without Bash (#526): say so, whatever the leaf said
            _note_bash_unavailable(plan_advisory_artifact(d, leaf_id), dead)


def _note_bash_unavailable(artifact: Path, evidence: str) -> None:
    """Add the harness's own account to a review the leaf delivered while Bash was
    dead (#526). The prompt asks the leaf to disclose it; this does not depend on the
    leaf remembering to. A blockquote, not a bullet: it is not a finding, so it never
    counts toward ``findings`` or triggers the revision pass.

    A review the leaf CLOSED keeps its completion trailer as its last line (#541): the note
    goes in just above it. Appended below, it would un-close the review, and a closed review
    that quotes a leaf-status marker would then be read as a placeholder — the leaf's own
    statement that it finished, undone by the harness's annotation."""
    text = artifact.read_text(encoding="utf-8")
    note = ("> **pdca:** Bash was unavailable to this reviewer. The vendor sandbox could "
            "not start on this host, so every Bash call it made failed before running "
            f"(`{evidence}`) and it ran no commands; this review was delivered without "
            "Bash.\n")
    above, _nl, closing = text.rstrip().rpartition("\n")
    if closing.strip() == assemble.LEAF_COMPLETE_TRAILER:
        text = f"{above.rstrip()}\n\n{note}\n{closing.strip()}\n"
    else:
        text += ("" if text.endswith("\n") else "\n") + "\n" + note
    artifact.write_text(text, encoding="utf-8")


def _stub_plan_advisory(d: Path, spec: dict, leaf_id: str) -> None:
    role = spec.get("role") or "refute the brief (root cause, success criterion, scope)"
    plan_advisory_artifact(d, leaf_id).write_text(
        f"# Plan advisory — {leaf_id} (stub)\n\nLens: {role}.\n\n"
        f"- NEEDS-HUMAN — plan-advisory lens is a stub here; a real `{leaf_id}` leaf "
        "(family/argv in [[leaves.plan_advisory]]) reviews the brief and lists findings. "
        "The human adjudicates at sign-off.\n"
        f"\n{assemble.LEAF_COMPLETE_TRAILER}\n",   # it finished (#541) — see `_stub_review`
        encoding="utf-8")


def _plan_advisory_unavailable(d: Path, leaf_id: str, reason: str, *,
                               failure: str = _FAIL_SUBSTANTIVE,
                               error_log: Path | None = None) -> None:
    print(f"leaves: {d.name} — plan advisory '{leaf_id}' unavailable ({reason})",
          file=sys.stderr)
    action = ("make the host able to start the sandbox, then re-run it"  # #526
              if failure == _FAIL_SANDBOX else "re-run it")
    plan_advisory_artifact(d, leaf_id).write_text(
        f"# Plan advisory — {leaf_id} — NOT COMPLETED\n\n"
        + _unavailable_classification(failure, error_log)
        + f"- NEEDS-HUMAN — plan-advisory leaf '{leaf_id}' did not produce findings "
        f"({reason}); {action} or adjudicate by hand.\n",
        encoding="utf-8")


def _plan_revision_prompt(cfg: Config, bundles: list[Path]) -> str:
    per_bundle = "\n".join(
        f"- {d}: findings in " + ", ".join(
            p.name for p in sorted(d.glob("plan-advisory-*.md"))
            if p.name != "plan-advisory-decorrelation.md")
        for d in bundles)
    return (
        "You are the Plan leaf on a REVISION pass (issue #301) — do not re-plan from "
        "scratch and do not implement. An antagonistic plan review raised findings "
        "against the brief(s) below. For each bundle: read its plan-advisory-*.md, then "
        "either revise brief.md in place to address a finding, or append a short "
        "`Plan-review response:` line under the brief stating why the brief stands. "
        "Keep the parsed `- **Label:** value` field shape. One pass, no new bundles.\n"
        + per_bundle
    )


def _brief_snapshot(cfg: Config) -> dict[str, str]:
    """Content-hash snapshot of every non-placeholder brief in the bundle root, keyed
    by bundle name — the pre-session "before" picture `_fresh_plan_briefs` diffs
    against (#301 review round 5's content-hash rule, shared by `do_plan` and
    `do_plan_batch` so a single-bundle session's PLAN reach is snapshotted the same
    way a batch session's is, #480). An unfilled template copy is NOT briefed (round
    2 — the same placeholder semantics as `state.state()`, #113): the session
    replaces it with a real brief that must get its plan review. A bundle a running
    flow holds (#1127) is in neither this nor `_fresh_plan_briefs`: never read or reviewed."""
    return {d.name: _brief_sha(d) for d in hold.unheld(cfg.bundle_root.glob("issue_*"))
            if (d / "brief.md").exists() and not brief.is_placeholder(d / "brief.md")}


def _fresh_plan_briefs(cfg: Config, briefed_before: dict[str, str]) -> list[Path]:
    """Every bundle in the root a Plan session authored or REWROTE a brief for, against
    the pre-session `_brief_snapshot` (#301 review round 5's content-hash rule).

    Shared by `do_plan` and `do_plan_batch` (#480) so a single-bundle session's
    plan-advisory reach matches the batch session's: a `pdca split <id> --accept`
    run INSIDE either session's planner call writes authored briefs into new child
    bundles neither call was individually handed, and this re-scan over the whole
    root (not just the bundle the caller started with) is what picks them up.
    Terminal bundles (a split parent that reached `close-disposition`) and
    placeholder briefs are excluded downstream, by `run_plan_advisory_batch`
    itself — the one choke point both Plan paths funnel through — so a bundle
    marked terminal by a split accepted mid-session is filtered there whether it
    reached this list or not."""
    return sorted(d for d in hold.unheld(cfg.bundle_root.glob("issue_*"))
                  if (d / "brief.md").exists()
                  and (d.name not in briefed_before
                       or _brief_sha(d) != briefed_before[d.name]))


def run_plan_advisory_batch(cfg: Config, bundles: list[Path]) -> None:
    """The Plan-beat advisory pass over freshly briefed bundles (issue #301).

    Per bundle: run the selected plan-advisory leaves (artifacts). Then, if any bundle
    has findings, ONE planner revision invocation covers them all (bounded by
    construction — never a loop), and each reviewed bundle gets its benefit record.
    No-op when nothing is configured or nothing is reviewable (a placeholder brief is
    a template, not a plan — reviewing it would grade boilerplate). A bundle carrying
    `close-disposition` (terminal — split parent decomposed rather than built,
    `split.py:862`) is excluded on BOTH Plan paths (#480): the parent's superseded
    brief must never trigger the revision session over a bundle nothing will build."""
    if not cfg.plan_advisory_leaves:
        return
    reviewed = [d for d in bundles
                if (d / "brief.md").exists() and not brief.is_placeholder(d / "brief.md")
                and not (d / state.CLOSE_MARKER).exists()]
    ran: dict[Path, list[str]] = {}
    for d in reviewed:
        # A rewritten brief (or a changed pool/`when` selection) must not inherit the
        # PREVIOUS review's artifacts (#301 review round 6): stale findings would
        # re-enter _plan_findings and §6 and could trigger a revision — or block
        # sign-off — against a brief they never reviewed. Cleared BEFORE selection,
        # so they vanish even when the new brief matches no leaf.
        for stale in d.glob("plan-advisory-*"):
            stale.unlink(missing_ok=True)
        ids = _run_plan_advisory_leaves(d, cfg)
        if ids:
            ran[d] = ids
    if not ran:
        return
    before = {d: _brief_sha(d) for d in ran}
    with_findings = [d for d in ran if _plan_findings(d) > 0]
    if with_findings and cfg.planner.mode == "command":
        # Contained like the advisory leaves themselves (#301 review round 3): the
        # revision is an OPT-IN advisory step, and a planner that exits non-zero here
        # must not fail an otherwise completed Plan beat (or skip the benefit records
        # below). The original briefs are untouched on failure → revised stays False.
        try:
            _invoke(cfg.planner, cfg.root, _plan_revision_prompt(cfg, with_findings), cfg=cfg,
                    extra_argv=_bundle_grant(with_findings, cfg, cfg.profile(cfg.planner)))
        except Exception as exc:  # noqa: BLE001 — advisory: never crash the Plan beat
            print(f"leaves: plan-advisory revision pass failed ({type(exc).__name__}: "
                  f"{exc}); briefs left as authored — findings stay open in §6",
                  file=sys.stderr)
    for d, ids in ran.items():
        after = _brief_sha(d)
        not_completed = _plan_not_completed(d)
        (d / PLAN_ADVISORY_BENEFIT).write_text(json.dumps({
            "before_sha": before[d],
            "after_sha": after,
            "revised": after != before[d],
            "findings": _plan_findings(d),
            # #526: without these, a leaf that never reviewed the brief records the same
            # `findings: 0, revised: false` as one that reviewed it and found nothing —
            # and a run of those would convict plan review at Act for an environment
            # fault. `completed` is false iff some leaf left a placeholder; `not_completed`
            # names each such leaf with its leaf status (why: `sandbox-empty` = the host).
            "completed": not not_completed,
            "not_completed": not_completed,
            "leaves": ids,
        }, indent=2) + "\n", encoding="utf-8")


def run_plan_advisory(d: Path, cfg: Config) -> None:
    """Single-bundle convenience over :func:`run_plan_advisory_batch`."""
    run_plan_advisory_batch(cfg, [d])


# ----------------------------------------------------------------------------
# Leaf 3 — Check sign-off (signoff, interactive): Claude + human reach the OK.
# ----------------------------------------------------------------------------
def run_signoff(d: Path, cfg: Config) -> None:
    if cfg.signoff.mode == "command":
        # Exit contract (#331): when the session ends, handoff.session reports a missing
        # or malformed decision token (or an iterate-*/discontinue with no rationale) to
        # the human. Report only, never a block (#534).
        with handoff.session(cfg, "signoff", [d]) as henv:
            # This bundle's own target checkout, and only it (#494): §6 items routinely
            # ask the human to check the patch against the source it was built on.
            _invoke(cfg.signoff, cfg.root, _signoff_prompt(d), cfg=cfg, env=henv or None,
                    extra_argv=_bundle_grant([d], cfg, cfg.profile(cfg.signoff)))
        return
    _stub_signoff(d, cfg)


def _signoff_prompt(d: Path) -> str:
    return (
        f"You are the Check sign-off leaf. Review {d}/SUMMARY.md, {d}/patch.diff, "
        f"{d}/check-gates.md and {d}/check-review.md together with the human. Help "
        f"the human clear the §6 NEEDS-HUMAN items in {d}/SUMMARY.md (change "
        f"`- [ ]` to `- [x]` only with their explicit OK). Then write the agreed "
        f"decision as a single token — one of: {', '.join(sorted(VALID_DECISIONS))} — "
        f"into {d}/{SIGNOFF_DECISION}. For an iterate, add the rationale (why rejected / "
        f"what to change) on the lines below the token; for discontinue, the rationale (why "
        f"discontinued / where the work goes instead). Do not edit §9 yourself; the "
        "driver records it under a deterministic guard. When the decision is written, "
        f"verify this leaf's exit contract with `/handoff {d.name}` — the rationale "
        "lines are the carry-forward the driver folds into the next attempt's brief. "
        "`/handoff` is your self-check; when the session ends, the driver reports a "
        "missing or malformed decision to the human."
    )


def _stub_signoff(d: Path, cfg: Config) -> None:
    # Simulate the human clearing §6 and accepting, so the offline flow completes.
    summary = d / "SUMMARY.md"
    if summary.exists():
        text = summary.read_text(encoding="utf-8")
        summary.write_text(text.replace("- [ ]", "- [x]"), encoding="utf-8")
    (d / SIGNOFF_DECISION).write_text("accept\n", encoding="utf-8")


def run_signoff_batch(cfg: Config, bundles: list[Path]) -> None:
    """Batch sign-off: ONE interactive session walks several halted bundles.

    Mirrors :func:`do_plan_batch` — command mode runs a single seeded session over
    the whole (cheap-first) chunk, so the human signs off N bundles without N session
    startups + re-orientations; stub mode loops the per-bundle stub. Each bundle's
    decision is written as soon as it is decided, so a session that ends early keeps
    the bundles already done. The flow chunks the queue so one session is bounded
    (``flow.SIGNOFF_BATCH_SIZE``). The headless reviewer is deliberately NOT batched
    (kept per-bundle/sandboxed for independence + drop-isolation)."""
    if not bundles:
        return
    if cfg.signoff.mode == "command":
        # Exit contract (#331): every bundle of the batch is registered, so the report
        # at session end names each bundle still without a valid decision (#534).
        with handoff.session(cfg, "signoff", list(bundles)) as henv:
            # One session, several bundles: each bundle's own resolved checkout is
            # admitted, exactly once (#494) — a batch may span repos.
            _invoke(cfg.signoff, cfg.root, _signoff_batch_prompt(bundles), cfg=cfg,
                    env=henv or None,
                    extra_argv=_bundle_grant(list(bundles), cfg,
                                             cfg.profile(cfg.signoff)))
        return
    for d in bundles:
        _stub_signoff(d, cfg)


def _signoff_batch_prompt(bundles: list[Path]) -> str:
    listing = "\n".join(f"  - {d}" for d in bundles)
    return (
        "You are the Check sign-off leaf, in BATCH mode: this ONE session covers "
        f"several bundles (cheap-first):\n{listing}\n"
        "Work them in order. For EACH bundle, review its SUMMARY.md / patch.diff / "
        "check-gates.md / check-review.md with the human, help clear that bundle's §6 "
        "NEEDS-HUMAN items (`- [ ]` → `- [x]` only with their explicit OK), then write "
        f"the agreed decision token — one of: {', '.join(sorted(VALID_DECISIONS))} — into "
        f"THAT bundle's {SIGNOFF_DECISION} file **as soon as it is decided** (so if the "
        "session ends early the finished bundles keep their decisions). Every write names "
        "its own `issue_<id>` bundle — never leave an item ambient to the batch or write "
        "it into the wrong bundle. Do not edit §9 yourself; the driver records it under a "
        "deterministic guard. After EACH bundle's decision is written, verify it with "
        "`/handoff issue_<id>` (one bundle per invocation — ids are required). That is "
        "your self-check; when the session ends, the driver reports every listed bundle "
        "still without a valid decision to the human. To stop early on purpose, record "
        "why with `python3 .claude/hooks/handoff_guard.py --abandon \"<why>\"`."
    )


def signoff_decision(d: Path) -> str:
    """The decision token (first line of ``signoff-decision``), or "" if absent/invalid.

    The file is ``<token>`` optionally followed by a free-text **rationale** on the
    remaining lines (read by :func:`signoff_rationale`) — the human's "why iterate /
    what to change" the driver carries forward into the brief on an iterate."""
    p = d / SIGNOFF_DECISION
    if not p.exists():
        return ""
    lines = p.read_text(encoding="utf-8").splitlines()
    token = lines[0].strip() if lines else ""
    return token if token in VALID_DECISIONS else ""


def signoff_rationale(d: Path) -> str:
    """The iterate rationale the sign-off leaf wrote below the token, or "" if none.

    Lines after the first of ``signoff-decision`` — the actionable insight ("why this
    Do attempt was rejected / what to change next") that the flow records into §9 and
    the driver folds into the brief's carry-forward so the next iteration isn't blind."""
    p = d / SIGNOFF_DECISION
    if not p.exists():
        return ""
    return "\n".join(p.read_text(encoding="utf-8").splitlines()[1:]).strip()


# ----------------------------------------------------------------------------
# Leaf 4 — Act (act, interactive): review frozen cycles, suggest deltas if sensible.
# ----------------------------------------------------------------------------
def run_act(cfg: Config, date: str) -> None:
    # Concurrent Act WRITERS serialize via the shared session lock (#299 review
    # rounds 11/12): two flows completing at once both pass act_due before either
    # advances the marker — and a manual `act log --append` takes the SAME lock —
    # so the frontier union is never asked to undo duplicate act-log entries over
    # one snapshot. The auto path WAITS for the active session (#299 review round
    # 14) rather than skipping: a skip would leave this flow's newly frozen
    # bundles without their promised automatic review until some unrelated later
    # flow completed. The cadence re-check below then decides whether anything is
    # left to review.
    with act_mod.act_session(cfg, wait=True) as held:
        if not held:  # only an unopenable lock file (never contention) lands here
            print("leaves: cannot open the Act session lock — Act skipped this run; "
                  "its cycles stay unreviewed for the next due Act", file=sys.stderr)
            return
        # Re-check the cadence UNDER the session lock: the other session may have
        # just finished and advanced the frontier past our threshold — reviewing
        # again would duplicate its entry over the same cycles.
        if not act_mod.act_due(cfg):
            print("leaves: Act no longer due — a concurrent session advanced the "
                  "review frontier; skipped", file=sys.stderr)
            return
        # Snapshot the frozen set BEFORE the session (#299 review round 5): the
        # review can only have covered what existed when it started — a bundle
        # freezing mid-session must stay unreviewed, and re-globbing afterwards
        # would push it past the frontier unseen. Fingerprints ride the SAME
        # snapshot (#299 review round 17): a bundle recreated while the leaf runs
        # must be attested by the hash the review read, not by post-session disk.
        covered = act_mod.frozen_bundles(cfg)
        snap_fps = {d.name: act_mod._fingerprint(d) for d in covered}
        started = time.time()
        if cfg.act.mode == "command":
            # Exit contract (#331): the driver supplies the session-start act-log
            # baseline (an end-of-session check structurally cannot take one), so
            # /handoff can distinguish the entry THIS session wrote from a prior one.
            with handoff.session(cfg, "act") as henv:
                # Admit the checkouts the REVIEWED bundles name (#494) — the snapshot
                # `covered`, the same set the prompt indexes and the frontier advances
                # over, so Act reads no repo it was not handed.
                _invoke(cfg.act, cfg.root, _act_prompt(cfg, date, bundles=covered),
                        cfg=cfg, env=henv or None,
                        extra_argv=_bundle_grant(covered, cfg, cfg.profile(cfg.act)))
        else:
            _stub_act(cfg, date, bundles=covered)

        # Advance the review frontier (issues #109/#299) whenever the Act beat
        # runs — even if a command-mode Act judged "no delta" and wrote no act-log
        # entry, the review happened, over exactly the pre-session snapshot.
        # delta_guard applies the mid-session delta protection INSIDE the marker's
        # critical section (#299 review round 7 — a scan out here would race
        # revalidate's unmark_reviewed); the stamp's `changed` verdict decides, so
        # a confirming revalidation doesn't withhold.
        act_mod.mark_reviewed(cfg, reviewed=covered, date=date, delta_guard=started,
                              fingerprints=snap_fps)


def _act_prompt(cfg: Config, date: str, bundles: list[Path] | None = None) -> str:
    # `bundles` is run_act's pre-session snapshot (#299 review round 13): indexing
    # here must describe EXACTLY the set the frontier will advance over — a bundle
    # freezing between the snapshot and this call would otherwise be reviewed (and
    # logged) now, left out of the frontier, and reviewed AGAIN next cadence.
    entries = act_mod.index(cfg, bundles=bundles)
    act_mod.register_signals(cfg, entries, date)  # track recurring signals (#149)
    recs = act_mod.recurrences(cfg, entries)
    index_md = act_mod.render_index(entries, act_mod.patterns(entries),
                                    act_mod.load_ledger(cfg), recs)
    return (
        "You are the Act leaf — cross-cycle process review. Below is the read-only "
        "index of frozen cycles and recurring signals. With the human, decide which "
        "process deltas (spec template / ruleset / gates / agent skills) are sensible "
        f"— suggest improvements ONLY if warranted. Append a dated entry for {date} to "
        "process/act-log.md — when no delta is warranted, still append the dated entry "
        "saying so (the exit contract requires the session to NAME the entry it wrote). "
        f"Then verify with `/handoff {date}` — it checks the entry against the driver's "
        "session-start baseline. Never re-decide a contribution's disposition."
        "\n\n--- ACT INDEX ---\n" + index_md
    )


def _stub_act(cfg: Config, date: str, bundles: list[Path] | None = None) -> None:
    # Same snapshot rule as _act_prompt (#299 review round 13).
    entries = act_mod.index(cfg, bundles=bundles)
    act_mod.register_signals(cfg, entries, date)  # track recurring signals (#149)
    recs = act_mod.recurrences(cfg, entries)
    text = act_mod.scaffold_entry(entries, act_mod.patterns(entries), date=date, recs=recs)
    act_mod.append_entry(cfg, text)


# ----------------------------------------------------------------------------
# Leaf 5 — Publish (publisher, interactive): the closing STEP of Check.
# Writes the two contribution artifacts (commit-msg.txt + pr-description.md, the
# T4 gate's inputs); the deterministic `publish` module does the git/draft-PR.
#
# The trust boundary is the accept path (issue #931): the driver, not a model, pushes and
# opens the PR, and everything this leaf reads is downstream of tracker text and of the
# builder. So it is not HANDED a forge or git credential that could make a publish real:
# no `gh` login (not in its environment, not in a config file, not in the OS keyring), no
# git credential, and no git transport to push or fetch with. Nor is it handed the target
# checkout, whose `origin` the driver pushes to: it is granted a disposable clone with no
# remote, or nothing (issue #932, :func:`_publisher_copy`). Everything else it inherits
# is left exactly as the parent has it, the model CLI's own login, a cloud's keys and HOME
# among them. This is a narrowing of default reach, not a sandbox: a deliberate re-point
# (`unset GH_CONFIG_DIR DBUS_SESSION_BUS_ADDRESS`, a config path under HOME) still reaches
# the operator's login. Nor does it protect the target checkout: the leaf keeps Bash, so it
# can still reach the real checkout by its path, and local git needs no transport, so it
# can still write config or hooks there, which publish's own later git calls would run
# (#933). docs/03-plan.md, STOP discipline.
# ----------------------------------------------------------------------------
#: Inherited keys the publisher leaf never holds: the SSH agent's; the D-Bus starter's,
#: whose address can name the session bus :func:`_publisher_scrub_env` cuts off; the forge
#: tokens a CI job may carry under names outside the prefixes below (GitLab's `GL_TOKEN`
#: and job token, a GitHub Actions runner's OIDC-request and runtime tokens), which the
#: reviewer's sandbox denies as well (:data:`_DENIED_ENV_VARS`); and an inherited
#: `PDCA_TARGET` / `PDCA_WORKTREE`, which the operator's shell may carry and which could
#: name the real checkout (:func:`run_publish` sets `PDCA_TARGET` to the copy, if any).
_PUBLISHER_DROP_NAMES = frozenset({"SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS",
                                   "SSH_ASKPASS_REQUIRE", "DBUS_STARTER_ADDRESS",
                                   "DBUS_STARTER_BUS_TYPE", "GL_TOKEN", "CI_JOB_TOKEN",
                                   "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_RUNTIME_TOKEN",
                                   "PDCA_TARGET", "PDCA_WORKTREE"})
#: Whole groups it never holds: each forge CLI's settings and tokens, and all of git's.
#: `GIT_CONFIG_COUNT` / `GIT_CONFIG_PARAMETERS` could name a credential helper behind the
#: empty config files, and `GIT_DIR` could re-point a `git -C` call at another repository.
#: :func:`_publisher_scrub_env` sets back the few it wants set. These two lists are the
#: whole rule: a key under any other name is never dropped. docs/03-plan.md (STOP
#: discipline) spells them out for the operator, who reads them to learn why a key
#: vanished: change the two together.
_PUBLISHER_DROP_PREFIXES = ("GIT_", "GH_", "GITHUB_", "GITLAB_", "GLAB_", "BITBUCKET_",
                            "GITEA_", "FORGEJO_")
#: The oldest git that honours ``GIT_CONFIG_GLOBAL`` / ``GIT_CONFIG_SYSTEM`` (2.32.0;
#: ``GIT_CONFIG_COUNT`` came in 2.31.0). An older git ignores them and reads the operator's
#: ``~/.gitconfig``, credential helper included, so the publisher leaf is not started on
#: one (:func:`_publisher_git_refusal`).
_PUBLISHER_MIN_GIT = (2, 32)
#: The one line ``git --version`` prints, whole: ``git version`` and the version git's build
#: stamps in. That is MAJOR.MINOR.PATCH, each of one to nine ASCII digits, then any
#: dot-separated words a release candidate, a dev build or a vendor adds
#: (``2.53.0.rc1.12.gabcdef0``, ``2.47.1.windows.1``), then at most one note in parentheses
#: (``2.39.5 (Apple Git-154)``). Anything else (``2.53garbage``, ``2.53``, a second line, a
#: number of ten digits or more) is a version that can't be read. No git prints a longer
#: number, and the bound keeps each one far under the digit limit Python's ``int()`` has
#: (4,300 by default, 640 at the lowest it can be set): past it ``int()`` raises, and
#: publish would crash instead of refusing.
_GIT_VERSION_LINE = re.compile(
    r"git version ([0-9]{1,9})\.([0-9]{1,9})\.[0-9]{1,9}"
    r"(?:\.[0-9A-Za-z]+)*(?: \([^()\n]+\))?")
#: The extensions cmd.exe tries for a bare command name when Windows has no ``PATHEXT``.
_CMD_PATHEXT = ".COM;.EXE;.BAT;.CMD"
#: The publisher's copy (:func:`_publisher_copy`) is a clone inside a directory of its own,
#: ``<checkout>.pdca-publish-<pid>-<random>``, beside the checkout; ``<pid>`` is the driver
#: that made it. The driver writes the marker file into that directory BEFORE it clones,
#: and removes it LAST (:func:`_remove_publisher_copy`). Both are single-sourced for the
#: footprint sweep (``sweep._publisher_copies``): a driver killed outright (SIGKILL, a
#: closed terminal) cannot remove its copy, even halfway through the clone, and one whose
#: removal stops partway leaves the rest, so the sweep removes a marked directory once
#: that pid is gone.
PUBLISH_COPY_INFIX = ".pdca-publish-"
PUBLISH_COPY_MARKER = "pdca-publish-copy"


def _publisher_drop_keys() -> tuple[str, ...]:
    """The inherited keys a publisher leaf must not hold: each one named in
    :data:`_PUBLISHER_DROP_NAMES` or under :data:`_PUBLISHER_DROP_PREFIXES`, and nothing
    else.

    A name is all there is to go on, so this narrows what the leaf is handed rather than
    proving it clean: a forge token under a name in neither list
    (``HOMEBREW_GITHUB_API_TOKEN``) still reaches it, and so does every credential that is
    not the forge's or git's — the model CLI's own login among them, which the leaf needs.
    """
    return tuple(name for name in os.environ
                 if name in _PUBLISHER_DROP_NAMES
                 or name.startswith(_PUBLISHER_DROP_PREFIXES))


def _publisher_scrub_env(scratch: Path) -> dict[str, str]:
    """The keys that point the publisher's ``gh``, ``glab`` and ``git`` away from the
    operator's login and config, backed by empty directories and an empty file under
    ``scratch``. Set over the drop (:func:`_publisher_drop_keys`), so they are the only
    ``GIT_*`` / ``GH_*`` / ``GLAB_*`` keys the leaf holds."""
    gh_config = scratch / "gh-config"
    gh_config.mkdir()
    glab_config = scratch / "glab-config"
    glab_config.mkdir()
    git_config = scratch / "gitconfig-empty"
    git_config.touch()
    return {
        # A session bus that does not exist. With no token in its environment or config,
        # gh (and glab) asks the OS keyring — the Secret Service on the session bus —
        # which is where `gh auth login` keeps the token on most Linux desktops. Every
        # D-Bus client takes this address first and never falls back, so nothing in the
        # leaf reaches the operator's bus. Dropping the key is not enough: gh then finds
        # /run/user/<uid>/bus by itself, whatever XDG_RUNTIME_DIR says.
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={scratch / 'no-session-bus'}",
        "GH_CONFIG_DIR": str(gh_config),
        "GLAB_CONFIG_DIR": str(glab_config),
        "GIT_CONFIG_GLOBAL": str(git_config),
        "GIT_CONFIG_SYSTEM": str(git_config),
        "GIT_CONFIG_COUNT": "0",
        "GIT_SSH_COMMAND": "false",
        "GIT_ASKPASS": "false",
        "GIT_TERMINAL_PROMPT": "0",
        # An empty allow-list, so git refuses every transport by name. Not the network:
        # git's HTTP layer reads $HOME/.netrc itself, with no config to turn that off, and
        # HOME stays (the model CLI's own login lives there). Not `file`: a local path is a
        # transport too, so `git push <path> …` cannot write refs into another repository
        # on this disk. And no remote helper under any name (`ext::<command>`,
        # `<name>::<address>`, a URL scheme git does not know, `remote.<name>.vcs`), so an
        # installed helper with a login of its own is out of reach as well. Not "none":
        # git reads the list as names and would look up a helper called `none`. The one
        # name an empty list lets through is the empty one (`::<address>`), for which git
        # runs `git-remote-`; git ships no such program, and one the leaf writes there is
        # its own code, handed nothing by git. Reading the granted copy (log, diff, blame,
        # show) is local git and uses no transport; the driver builds that copy with
        # `file` allowed before the leaf starts (:func:`_publisher_copy`). Local writes
        # need no transport either, so this does NOT protect the real checkout, which the
        # leaf can still reach by its path, from `git -C <checkout> config …` or a
        # planted hook (#933).
        "GIT_ALLOW_PROTOCOL": "",
    }


def _writable(path: str) -> None:
    """Make ``path`` its owner's to remove again: no BSD file flags (``chflags``, where
    there are any) and mode 0700, which on Windows clears the read-only attribute.

    Never a symlink (it would change the link's target), and never a file with another
    name elsewhere: a hard link shares its mode and flags, so the change would land on
    that other file too (a checkout's object, should a leaf link one into its copy). An
    unlink on POSIX asks only the directory, so such a file still goes there; on Windows a
    read-only one stays, and the caller reports it."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or (not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1):
        return
    with contextlib.suppress(AttributeError, OSError):
        os.chflags(path, 0)
    os.chmod(path, stat.S_IRWXU)


def _unlink_writable(path: str) -> None:
    """``os.unlink`` of a file or a symlink (never followed). Refused, it makes its
    directory and the entry writable (:func:`_writable`) and unlinks once more."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except PermissionError:
        _writable(os.path.dirname(path))
        _writable(path)
        os.unlink(path)


def _rmtree_writable(path: str) -> None:
    """:func:`shutil.rmtree` of the directory ``path``, which follows no symlink. Refused
    (Git for Windows makes its object files read-only, and a leaf can make anything in
    its copy read-only), it makes what is left writable (:func:`_writable`), as
    :class:`tempfile.TemporaryDirectory` does for its own, and removes it once more.
    Any other failure, or a second refusal, is raised."""
    try:
        shutil.rmtree(path)
    except PermissionError:
        _writable(path)
        for root, dirs, files in os.walk(path):     # top-down: a directory is opened up
            for name in dirs + files:               # before os.walk reads it
                with contextlib.suppress(OSError):
                    _writable(os.path.join(root, name))
        shutil.rmtree(path)


def _remove_publisher_copy(holder: Path) -> str | None:
    """Remove ``holder``, the directory a publisher copy sits in (:func:`_publisher_copy`),
    with everything in it: the clone and whatever else a leaf left there first, the marker
    (:data:`PUBLISH_COPY_MARKER`) LAST. So a removal that stops partway (an entry that will
    not go, as a file another process holds open on Windows; a process killed mid-removal)
    leaves the marker beside what is left, and the sweep can still prove the directory the
    harness's and finish the job. None once ``holder`` is gone; else what stopped it, for
    the caller to report. Nothing is followed: in ``holder``'s place a symlink (or a file)
    is unlinked itself, and inside it :func:`_rmtree_writable` follows none."""
    try:
        if holder.is_symlink() or not holder.is_dir():
            holder.unlink(missing_ok=True)
            return None
        _writable(str(holder))                    # mkdtemp's 0700, should a leaf change it
        with os.scandir(holder) as entries:
            rest = [entry for entry in entries if entry.name != PUBLISH_COPY_MARKER]
        for entry in rest:
            if entry.is_dir(follow_symlinks=False):
                _rmtree_writable(entry.path)
            else:
                _unlink_writable(entry.path)
        _unlink_writable(str(holder / PUBLISH_COPY_MARKER))
        holder.rmdir()
    except OSError as exc:
        return str(exc) or type(exc).__name__
    return None


def _discard_publisher_copy(holder: Path) -> None:
    """:func:`_remove_publisher_copy`, saying on stderr what it could not remove."""
    left = _remove_publisher_copy(holder)
    if left:
        print(f"leaves: could not remove all of {holder}, the publisher leaf's copy "
              f"({left}); `pdca sweep` removes what is left once this process (pid "
              f"{os.getpid()}) has exited, as its marker is the last thing removed",
              file=sys.stderr)


def _publisher_copy(d: Path, cfg: Config, env: dict[str, str] | None,
                    git_exe: str | None, workdir: Path) -> Path | None:
    """A disposable local clone of ``d``'s target checkout for the publisher leaf to cite,
    or None (issue #932).

    ``git clone --no-checkout --no-hardlinks`` of the primary checkout into a fresh
    ``mkdtemp`` directory BESIDE it, every remote removed, and HEAD detached at the commit
    that the ref :func:`publish.cut_base` names resolves to in the primary. The objects are
    copied, not hardlinked as a local clone would have them: a hard link is the same file,
    so a mode the leaf (or the removal below) set on the copy's would be set on the
    checkout's. Nothing is fetched from a remote: that is the base as the primary last
    fetched it. Publish fetches again before it commits, so the copy can be behind the
    commit the PR is built on. A shallow primary clones over git's transport, which carries
    its branches but not a remote-tracking ref that has moved past them, so a commit the
    clone lacks is fetched from the primary by its hash, grafted where the primary is:
    never deeper than the primary holds it. A partial-clone primary can lack objects of
    that commit's tree (blobs it never needed), and git's checkout reports a missing blob
    yet exits 0, so a copy missing any object of the commit is refused, never handed over.
    ``patch.diff`` is applied UNCOMMITTED on top, with nothing staged, so plain ``git diff``
    (``--stat`` too) shows the whole change: every path it adds is intent-to-add, and in
    the place of a submodule it adds or bumps stands a repository that names the patch's
    commit and holds nothing else. Identity and signing are pinned in the copy's own
    config, as :func:`_reviewer_repo` pins its copy.

    The clone is ``<holder>/<checkout name>``. ``<holder>`` is
    ``<checkout>.pdca-publish-<pid>-<random>`` and holds :data:`PUBLISH_COPY_MARKER`,
    written before git touches the disk and removed after everything else
    (:func:`_remove_publisher_copy`), so whenever this process stops, what it leaves is
    provably the harness's and the sweep can remove it. The caller removes ``<holder>``
    (the returned path's parent) once the leaf returns. A copy this function does not
    return (a failed step, or Ctrl-C mid-build) it removes itself.

    None means the leaf is handed no target at all. A bundle with no patch, or whose target
    is not checked out on this disk, has nothing to ground on: None, silently. Every other
    None fails closed with one stderr note naming the ref: publish cuts no branch for the
    bundle, there is no git to build with, the ref does not resolve, git cannot read the
    checkout (in git's own words), the copy is incomplete, or the patch does not apply.
    Unlike :func:`_reviewer_repo`, there is no fallback to the real checkout.

    Every step runs ``git_exe``, the git the caller's version check asked, by its absolute
    path (None: there is none), and from ``workdir``, where the check asked it and the
    leaf starts, with ``-C`` naming the directory the step works in. Never a bare ``git``,
    and never from the checkout or the copy: a relative PATH entry is read in a program's
    own directory, and a version manager's shim picks its git by that directory, so either
    could hand a step there another program, the checkout's own or one the patch adds.
    And each runs under ``env``, the environment the leaf starts with (None: this
    process's own), so the operator's git config, hooks and credential helpers play no
    part, with one difference: `file`, the transport the clone and the shallow fetch read
    the primary through, is allowed here and not in the leaf (:func:`_publisher_scrub_env`).
    That holds only for a git that honours the scrub's empty config files, so the caller
    refuses an older one before this runs (:func:`run_publish`,
    :func:`_publisher_git_refusal`).
    """
    patch = d / "patch.diff"
    try:
        if not patch.is_file() or not patch.read_text(encoding="utf-8").strip():
            return None
    except (OSError, UnicodeDecodeError):
        return None
    primary = _primary_checkout(d, cfg)
    if primary is None:
        return None
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    # Every path handed to git below is a path, never a pattern (`*`, `:(glob)`).
    build_env = {**(os.environ if env is None else env), "GIT_ALLOW_PROTOCOL": "file",
                 "GIT_LITERAL_PATHSPECS": "1"}

    def run(where: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(git_exe), "-C", str(where), *args],
                              cwd=os.path.abspath(workdir), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace",
                              env=build_env)

    def said(done: subprocess.CompletedProcess) -> str:
        # What git says went wrong: its first `fatal:` / `error:` line, else its first
        # line. The lines after it are advice for another setup (`git config --global …`,
        # a file the empty config here never reads), and the note stays one line.
        lines = [line.strip() for line in done.stderr.splitlines() if line.strip()]
        return next((line for line in lines if line.startswith(("fatal:", "error:"))),
                    lines[0] if lines else "")

    def git(where: Path, *args: str) -> str:
        done = run(where, *args)
        if done.returncode != 0:
            raise OSError(f"git {args[0]}: {said(done) or 'failed'}")
        return done.stdout

    ref = "the base publish cuts from"
    holder: Path | None = None
    built = False
    try:
        cut = publish.cut_base(cfg, d)
        if cut is None:
            raise OSError("publish cuts no branch for this bundle: no usable target base, "
                          "or a `Stacks on` prerequisite with no published branch yet")
        ref = cut[1]
        if git_exe is None:
            raise OSError("there is no git on the leaf's PATH to build it with")
        if not (primary / ".git").exists():
            raise OSError("not a git checkout")
        resolved = run(primary, "rev-parse", "--verify", "--quiet", "--end-of-options",
                       f"{ref}^{{commit}}")
        sha = resolved.stdout.strip()
        if resolved.returncode != 0 or not sha:
            # `--quiet` keeps a ref that is not there silent, so anything git says is
            # another failure: a checkout owned by another user, one git cannot read.
            raise OSError(f"git rev-parse: {said(resolved)}" if said(resolved) else
                          "that ref does not resolve to a commit in the checkout")
        holder = Path(tempfile.mkdtemp(
            prefix=f"{primary.name}{PUBLISH_COPY_INFIX}{os.getpid()}-", dir=primary.parent))
        # Marked as the harness's before the clone, so the sweep can tell it from a
        # stranger's directory however early this process is killed.
        (holder / PUBLISH_COPY_MARKER).write_text(
            f"publisher leaf's copy of {primary} for {d.name}, made by pid {os.getpid()}\n",
            encoding="utf-8")
        dest = holder / primary.name
        git(primary.parent, "clone", "-q", "--no-checkout", "--no-hardlinks", str(primary),
            str(dest))
        for remote in git(dest, "remote").split():
            git(dest, "remote", "remove", remote)
        if run(dest, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}").returncode:
            # A shallow primary's clone holds its branches only. Fetch the one commit by
            # its hash, from the primary, never a remote: no deeper than the primary has
            # it, and `--update-shallow` records the graft, or its history is unreadable.
            git(dest, "fetch", "-q", "--no-tags", "--update-shallow", str(primary), sha)
        # Every object of the commit, or no copy. `--missing=print` lists what the copy
        # lacks as `?<id>` and fetches nothing; the copy has no remote to fetch from.
        missing = [line[1:] for line in git(dest, "rev-list", "--objects", "--no-walk",
                                            "--missing=print", sha).splitlines()
                   if line.startswith("?")]
        if missing:
            raise OSError(f"the checkout lacks {len(missing)} object(s) of {sha}, such as "
                          f"{missing[0]} (a partial clone that never fetched them)")
        git(dest, "checkout", "-q", "--detach", sha)
        for key, value in (("user.name", "pdca-publisher"),
                           ("user.email", "pdca-publisher@localhost"),
                           ("commit.gpgsign", "false")):
            git(dest, "config", key, value)
        # Uncommitted, and whole in plain `git diff`: `--index` stages the patch, then the
        # mixed reset unstages it, keeping every path the patch ADDS (a new file, a
        # rename's new name) in the index as intent-to-add. A plain work-tree apply leaves
        # those untracked, so `git diff` would show only the files the patch edits.
        git(dest, "apply", "--index", str(patch.resolve()))
        # A submodule the patch adds or bumps is a gitlink, a commit, which `git diff`
        # reads off the work tree as the commit the repository at its path has checked
        # out. The copy has none of the submodule's objects, and the reset would leave an
        # added one an intent-to-add FILE, which `git diff` shows deleted, and a bumped one
        # at the base's commit, which it does not show at all. So in each one's place
        # stands a repository holding just a HEAD that names the patch's commit, and an
        # added one is marked intent-to-add as what it is. Each gitlink the patch staged is
        # read first (`diff-index -z`: `:<old mode> <new mode> <old> <new> <status>`, then
        # the path).
        raw = git(dest, "diff-index", "--cached", "-z", "HEAD").split("\0")
        links = [(meta.split(), path) for meta, path in zip(raw[0::2], raw[1::2])
                 if meta.split()[1:2] == ["160000"]]
        git(dest, "reset", "-q", "--intent-to-add")
        hashes = git(dest, "rev-parse", "--show-object-format").strip() if links else ""
        for meta, path in links:
            added = meta[0] == ":000000"
            if added:              # the reset's intent-to-add file, which `add -N` keeps
                git(dest, "update-index", "--force-remove", "--", path)
            git(dest, "init", "-q", "--template=", f"--object-format={hashes}",
                str(dest / path))
            (dest / path / ".git" / "HEAD").write_text(meta[3] + "\n", encoding="utf-8")
            if added:
                git(dest, "add", "-N", "-f", "--", path)
        if links:
            # Nothing is inside a stand-in to look at, and git asked to look (a status
            # inside it) fails outright, so diff and status are told not to, here and over
            # what `.gitmodules` says for each stand-in (`ignore = none`, say).
            git(dest, "config", "diff.ignoreSubmodules", "dirty")
            named = run(dest, "config", "-f", ".gitmodules", "-z", "--get-regexp",
                        r"^submodule\..*\.path$")
            stood = {path for _meta, path in links}
            for entry in named.stdout.split("\0") if named.returncode == 0 else []:
                key, _, value = entry.partition("\n")
                if value in stood:
                    git(dest, "config", key.removesuffix(".path") + ".ignore", "dirty")
        built = True
        return dest
    except Exception as exc:  # noqa: BLE001 — no copy is a grounding loss, never fatal
        print(f"leaves: no copy of {primary} at {ref} for the publisher leaf ({exc}); it "
              "runs with no target grant and no $PDCA_TARGET, never on the real checkout",
              file=sys.stderr)
        return None
    finally:
        # A copy that is not handed back goes here, whatever stopped it: a failed step, or
        # Ctrl-C during the clone, checkout or apply. KeyboardInterrupt is not an
        # Exception, so the handler above lets it through and it carries on up once this
        # has run.
        if holder is not None and not built:
            _discard_publisher_copy(holder)


def _publisher_gits(env: dict[str, str] | None, cwd: str) -> list[str]:
    """Each program the publisher leaf's shell may run for a bare ``git``: for each way a
    shell looks that name up on the leaf's PATH, the first match, none listed twice.
    ``env`` and ``cwd`` are as for :func:`_publisher_git_refusal`; a relative or empty PATH
    entry is read against ``cwd``, as the leaf's own lookup reads it.

    A POSIX shell takes the first file named ``git``, as exec does. Windows has two other
    lookups: cmd and PowerShell take the first ``git`` plus an extension from ``PATHEXT``,
    tried in its order (``git.exe``, ``git.cmd``), and Git Bash, the shell Claude Code runs
    commands in there, takes the first ``git`` or ``git.exe``. Which shell the leaf gets is
    up to its CLI, so the git each lookup finds is asked. This keys on the environment's
    ``PATHEXT``, which Windows always sets (cmd's own default stands in if it is unset),
    rather than on ``os.name``: a Cygwin or MSYS2 Python calls itself POSIX and still runs
    Windows' ``git.exe`` for ``git``. Without a ``PATHEXT`` no shell runs a ``git.exe`` for
    ``git``, so none is asked. That matters under WSL, which puts Windows' own ``git.exe``
    on the PATH: refusing over it (old, or not runnable with interop off) would stop
    publish for a git the leaf never runs. The tests drive the Windows lookups on a POSIX
    host by handing the leaf a Windows ``PATHEXT``; the two ``os.name == "nt"`` branches
    have no native Windows run behind them (docs/03-plan.md lists that residual)."""
    dirs = [os.path.join(cwd, entry) for entry in os.get_exec_path(env)]
    pathext = ((os.environ if env is None else env).get("PATHEXT")
               or (_CMD_PATHEXT if os.name == "nt" else ""))
    exts = [ext for ext in pathext.split(";") if ext]
    lookups = [] if os.name == "nt" else [("git",)]
    if exts:
        # Windows ignores case, and PATHEXT spells `.EXE` where the file is `git.exe`: try
        # both spellings, so a case-sensitive file system matches as well.
        lookups += [tuple(dict.fromkeys(f"git{c}" for ext in exts
                                        for c in (ext.lower(), ext))),
                    ("git", "git.exe")]

    def first(names: tuple[str, ...]) -> str | None:
        for found in (os.path.join(d, name) for d in dirs for name in names):
            if (os.path.exists(found) and os.access(found, os.X_OK)
                    and not os.path.isdir(found)):
                return found
        return None

    return list(dict.fromkeys(git for git in map(first, lookups) if git))


def _publisher_git_refusal(env: dict[str, str] | None, cwd: Path) -> str | None:
    """Why the publisher leaf must not start with the git it would run, or None when it
    may. ``env`` is the whole environment the leaf starts with (:func:`_leaf_env`: the
    drop, the scrub keys and the handoff keys included; None is this process's own, as the
    leaf inherits it then) and ``cwd`` the directory it starts in. Its git is what the
    leaf's shell runs for a bare ``git`` on that PATH — on Windows, ``git.exe`` and its kin
    (:func:`_publisher_gits`) — and each one is asked for its version there, with that
    environment: a wrapper or a version manager's shim (asdf, mise) that picks the git by
    its directory or by its environment answers as it will answer the leaf. What this
    cannot see is a change the leaf's own CLI makes for the shell it runs commands in (a
    PATH rebuilt from the operator's shell profile, a variable of its own): a git reached
    only that way is not asked.

    A git older than 2.32 ignores ``GIT_CONFIG_GLOBAL`` / ``GIT_CONFIG_SYSTEM``, so it
    would still read the operator's ``~/.gitconfig`` — and ``git credential fill`` would
    reach the credential helper named there. Fails closed: a ``git --version`` that fails,
    or that prints anything but git's own one line (:data:`_GIT_VERSION_LINE`), counts as
    too old. No git at all is fine: there is no git to reach a helper with."""
    base = os.path.abspath(cwd)
    for git in _publisher_gits(env, base):
        try:
            ran = subprocess.run([git, "--version"], cwd=base, env=env,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            said = f"could not be asked its version ({exc})"
        else:
            out = ran.stdout.removesuffix("\n")
            line = _GIT_VERSION_LINE.fullmatch(out)
            if (ran.returncode == 0 and line
                    and (int(line[1]), int(line[2])) >= _PUBLISHER_MIN_GIT):
                continue
            shown = repr(out if len(out) <= 80 else out[:80] + "...")
            if ran.returncode != 0:
                said = f"--version failed (exit {ran.returncode})"
            elif not out:
                said = "--version printed nothing"
            elif not line:
                said = f"reports {shown}, which is not a version git prints"
            else:
                said = f"reports {shown}"
        return (f"{git} {said}. A git before {'.'.join(map(str, _PUBLISHER_MIN_GIT))} "
                "ignores GIT_CONFIG_GLOBAL and GIT_CONFIG_SYSTEM, so the leaf's git would "
                "still read your ~/.gitconfig and reach the credential helper it names, and "
                "a version that can't be read counts as older")
    return None


def run_publish(d: Path, cfg: Config) -> None:
    if cfg.publisher.mode == "command":
        # A non-claude publisher has no PreToolUse STOP hook, so give it the same `gh` PATH
        # shim the builder gets (guard.py) — else a codex/other publisher could `gh pr ready`
        # / `merge` itself, which is the human's Check sign-off, not the model's (best-effort;
        # a no-op for claude, whose native hook already enforces this).
        profile = families.resolve(cfg.publisher.family, cfg.families)
        env = None if profile.native_guard else guard.shim_env(cfg, None)
        drop = _publisher_drop_keys()
        workdir = cfg.root
        # Exit contract (#331), merged over the gh-shim env: when the session ends,
        # handoff.session reports a missing or lint-failing contribution artifact
        # (existence + the instance's deterministic lint) to the human (#534).
        with handoff.session(cfg, "publisher", [d]) as henv, \
                tempfile.TemporaryDirectory(prefix="pdca-publish-env-",
                                            ignore_cleanup_errors=True) as tmp:
            # No forge or git credential and no git transport (#931): the inherited
            # forge/git keys are dropped and gh / glab / git are pointed at empty config.
            # The drop is passed on its own, so it holds even when henv is {} (handoff
            # could not register its state file) and there is no shim env.
            merged = {**(env or {}), **henv, **_publisher_scrub_env(Path(tmp))}
            # The scrub points git at empty config files, which an old git ignores. On
            # one, the leaf is not started at all (#931, fail closed): `publish` then stops
            # with the two texts missing, as when the leaf writes none, and the human can
            # write them and publish again. Nor is its copy built (#932): the driver's own
            # clone, checkout and fetch for it would read the operator's config, hooks and
            # credential helper too. The git checked is each one the leaf's shell would run
            # for `git`, asked from `workdir` with the environment the leaf starts with:
            # the composition _invoke builds the spawn's environment with, here given the
            # same overlay, drop and profile, sandbox-bin's PATH entry included (#950,
            # #1066), and nothing in between changes this process's own. Not closed: the
            # spawn reads sandbox_bin_dir() again, so an install or bubblewrap upgrade
            # landing in between can still change its PATH. All but PDCA_TARGET, which
            # names the copy, so it is set once this passes.
            leaf_env = _with_sandbox_bin(_leaf_env(merged, drop), profile)
            refusal = _publisher_git_refusal(leaf_env, workdir)
            if refusal:
                print(f"leaves: the publisher leaf is not started: {refusal}. Upgrade git, "
                      f"or write {d / 'commit-msg.txt'} and {d / 'pr-description.md'} "
                      "yourself and publish again.", file=sys.stderr)
                return
            # The copy is built with a git that check just asked, by its path and from
            # `workdir`, where it asked, so no step in another directory reaches another git
            # (a relative PATH entry, a shim that picks git by directory). On Windows its
            # `.exe`: a `git.cmd` runs under cmd.exe, which parses its arguments again, and
            # those include paths the patch names.
            build_git = next((git for git in _publisher_gits(leaf_env,
                                                             os.path.abspath(workdir))
                              if os.name != "nt" or git.lower().endswith(".exe")), None)
            copy: Path | None = None
            try:
                # No push-capable remote either (#932): the target is a no-remote copy of
                # the checkout, built with the environment the leaf starts with, or
                # nothing. Never the real checkout, whose `origin` the driver pushes to.
                copy = _publisher_copy(d, cfg, leaf_env, build_git, workdir)
                if copy is not None:
                    merged["PDCA_TARGET"] = str(copy)
                # The publisher is told to cite the target, so its copy is admitted (#494)
                # instead of asking the human. The real checkout never is (#932): the
                # deterministic half of publish runs git against that tree, not this leaf.
                _invoke(cfg.publisher, workdir, _publish_prompt(d, cfg, copy),
                        env=merged, cfg=cfg, drop_env=drop,
                        extra_argv=_grant_argv([copy] if copy is not None else [], profile))
            finally:
                # However the session ends, Ctrl-C included: the copy's whole directory,
                # its marker last. A driver killed outright runs no `finally`, and a
                # removal that stops partway leaves the rest; either way the marked
                # directory is left to the sweep (PUBLISH_COPY_INFIX).
                if copy is not None:
                    _discard_publisher_copy(copy.parent)
        return
    _stub_publish(d, cfg)


def _publish_prompt(d: Path, cfg: Config, copy: Path | None = None) -> str:
    issue_id = d.name.removeprefix("issue_")
    grounding = (
        f"cite the target source from `$PDCA_TARGET` ({copy}) with `git -C \"$PDCA_TARGET\" "
        "…` (never `cd` there and then `git`). It is a disposable local clone, and git has "
        "no remote there: its HEAD is the fix's base AS LAST FETCHED by the target checkout, "
        "with patch.diff applied UNCOMMITTED on top and nothing staged, so `git diff` "
        "shows the whole change (the files it adds or renames too, and a submodule it adds "
        "or bumps, at the patch's commit; that submodule is a stand-in that holds none of "
        "its own history) and `git log` the base's history. It grounds what you write; it "
        "is not the tree the driver commits onto — `pdca publish` fetches again first, so "
        "that base may be newer."
        if copy is not None else
        "no copy of the target could be made for this session and `$PDCA_TARGET` is unset, "
        "so cite only what brief.md, build-notes.md and patch.diff show, and say so in the "
        "Verification trail rather than guess at a line."
    )
    target = brief.field(d / "brief.md", "repo + branch target", "target")
    pr_tpl = cfg.templates_dir / "pr-description.md.tpl"
    trailer = cfg.issue_trailer.format(id=issue_id) if cfg.issue_trailer else ""
    trailer_line = (
        f"The LAST line of commit-msg.txt is the issue trailer `{trailer}` (the T4 gate "
        "enforces it), preceded by a blank line with NOTHING appended after it — do not "
        "add a Co-Authored-By or any other trailer below it (a project may require the "
        "trailer to stand alone as a blank-separated last line). If no tracker id is "
        "assigned yet (the bundle id is not a real tracker number), OMIT the trailer "
        "entirely rather than invent a placeholder — `pdca publish --no-issue` records "
        "the contribution as id_pending for the human to fill the id in later. "
        if trailer else ""
    )
    # Only build the tracker link for a REAL ticket id — the bare ticket NUMBER (Mantis/GitHub
    # are numeric). A slug bundle (a fork issue, e.g. `820-build-toolchain-coverage`), a
    # `--no-issue` / id_pending placeholder (e.g. `PEND`), or any non-numeric id has no real
    # ticket, so `issue_url_pattern.format(id=…)` would yield a broken link — omit it then,
    # mirroring the trailer's id_pending handling (#192/#196). A non-numeric tracker simply
    # won't auto-link: the safe failure (no broken URL; the bare id still shows).
    real_ticket = issue_id.isdigit()
    issue_url = (cfg.issue_url_pattern.format(id=issue_id)
                 if cfg.issue_url_pattern and real_ticket else "")
    link_clause = (
        f" Put a clickable tracker link on the Summary's `Reported in [#{issue_id}]"
        f"({issue_url})` line so a reader can click through. Keep the closing `Fixes` "
        "trailer a BARE `#<id>` (never a Markdown link) — GitHub auto-closes only on a "
        "bare id after the keyword, so a linked trailer silently fails to close the issue."
        if issue_url else ""
    )
    return (
        "You are the Publish leaf — the closing work of Check. The fix for issue "
        f"{issue_id} is ACCEPTED; with the human, write TWO contribution artifacts in "
        f"{d}, following the project's contributor rules (docs/INTEGRATION.md §4). "
        f"Target: {target}. Read {d}/brief.md + {d}/build-notes.md + {d}/patch.diff for "
        f"content; {grounding} `gh` is not authenticated in this session, and git has no "
        "credential and no transport (it cannot fetch or push, not even to a local path), "
        f"by design. Also read {d}/SUMMARY.md §10 ('Act candidates'): fold any 'PR "
        "description must include …' (or commit-scoped) note into the artifact you write "
        "before drafting; a 'tracker-comment must include …' item is NOT yours (you write "
        "only commit-msg.txt + pr-description.md) — leave it (#177). A note is not permission "
        "to publish private context: your role's 'No private context' rule applies to what "
        "you fold in (#1142).\n"
        f"1) {d}/commit-msg.txt — a summary ≤70 chars, then a blank line, then the body "
        f"wrapped ≤80; reference any other commit by its FULL hash. {trailer_line}\n"
        f"2) {d}/pr-description.md — the Summary MUST open with a `**User impact:**` line "
        "stating the bug's USER-VISIBLE effect (what the user experiences) BEFORE Root "
        "cause, then the one-line change + What to look at (for non-implementors), then "
        f"Root cause / Fix, then a Verification claim→evidence trail citing path:lines on "
        f"the target branch; no internal jargon (see {pr_tpl}).{link_clause}\n"
        "Write ONLY those two files. Do NOT push, branch, or open a PR — the driver's "
        "`pdca publish` does the branch/apply/commit/push/draft-PR after you finish. "
        f"When both are written, verify with `/handoff {d.name}` — it checks both "
        "artifacts against the instance's deterministic contribution lint. That is your "
        "self-check; when the session ends, the driver reports anything still unmet to "
        "the human."
    )


def _stub_publish(d: Path, cfg: Config) -> None:
    # Offline placeholders, shaped to pass a contribution (T4) gate: summary ≤70,
    # blank line, body ≤80, the configured issue trailer last; PR body has the
    # sections that pr-description.md.tpl prescribes (accessible lead → internals →
    # verification trail, #106).
    issue_id = d.name.removeprefix("issue_")
    trailer = cfg.issue_trailer.format(id=issue_id) if cfg.issue_trailer else ""
    body = (
        f"Fix issue {issue_id} (stub contribution artifact)\n\n"
        "Stub commit body for the offline publish slice, wrapped under eighty\n"
        "characters so a contribution gate validates it cleanly.\n"
    )
    if trailer:
        body += f"\n{trailer}\n"
    (d / "commit-msg.txt").write_text(body, encoding="utf-8")
    # PR body mirrors pr-description.md.tpl: a `**User impact:**` opener BEFORE Root cause
    # and the issue-trailer form last, so the offline path keeps passing the T4
    # contribution gate (contribcheck).
    pr_trailer = trailer if trailer else f"References #{issue_id}"
    (d / "pr-description.md").write_text(
        "## Summary\n**User impact:** stub user-visible effect.\n\nstub one-line change.\n\n"
        "## What to look at\nstub.\n\n## Root cause\nstub.\n\n"
        "## Fix\nstub.\n\n## Verification\n- Claim: stub.\n- Checked: path:1 — stub.\n"
        "- Test: path:1 — stub regression test, fails pre-fix / passes post-fix.\n\n"
        f"{pr_trailer}\n",
        encoding="utf-8",
    )
