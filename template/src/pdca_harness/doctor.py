"""``pdca doctor`` — report every prerequisite of a real run, fix nothing.

Most checks are DERIVED from the parsed config, so they track ``pdca.toml``
edits automatically: every distinct command-leaf ``argv[0]`` must be on PATH
(with a per-family auth probe where one exists), ``gh`` must be present and
authenticated for publish/merge, the bundle root must be writable, and the
tracker ``notes_cmd``'s tool must resolve. Every command-mode Check reviewer, advisory
and plan advisory gets a **sandbox posture** row, judged as the run will spawn it
(#917): one weaker than the harness's own — not confined, or widened by a
`[leaves.sandbox]` key — is a REQUIRED failure unless its `posture_reason` records
why. A codex one is also put to the proof its spawn takes, `codex sandbox` under the
policy the harness runs it with (#981). When the harness will actually seed a **leaf
sandbox** that must start — every Check leaf it confines through one (#936), a claude
plan reviewer, a claude publisher (#929), which also gets a row of its own, a bounded
`[leaves.sandbox]` exemption — its dependencies are checked
too, because a sandbox that cannot start does not confine (#289). On Linux the leaf's
``bwrap`` is also probed for the nested user namespace the sandbox needs (#950).
Instance-specific prerequisites
(a Docker engine image, sibling checkouts, a scraper browser, …) are declared
as data in ``pdca.toml``::

    [[doctor.checks]]
    group = "engine"      # optional section header to print the row under
    id = "docker"
    cmd = "docker info"   # run with cwd = project root; exit 0 ⇒ OK
    hint = "https://docs.docker.com/engine/install/ — the gates run in a container"
    level = "WARN"        # status when it FAILS (default MISSING); WARN for optional
    required = false      # a failing required row makes the doctor exit non-zero

    [[doctor.checks]]     # per_lane: one row per [driver].lane, {lane}/{lanes} filled
    group = "workspace"
    id = "lane worktrees lane{lane}"
    cmd = "test -e ../repo-lane{lane}/.git"
    hint = "make worktrees LANES={lanes}"
    per_lane = true       # expands 0..lanes-1; nothing when lanes ≤ 1 (serial)
    level = "WARN"

Output contract (shared with any instance wrapper script): one row per check,
``OK | MISSING | UNAUTH | WARN`` plus a fix hint; exit 0 iff every REQUIRED
check passes; ``--strict`` escalates every non-OK row (CI). Read-only and
idempotent — the doctor never installs or changes anything.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

from .config import Config, LeafConfig

OK, MISSING, UNAUTH, WARN = "OK", "MISSING", "UNAUTH", "WARN"


class _Report:
    def __init__(self) -> None:
        self.required_failed = False
        self.non_ok = False

    def row(self, status: str, check: str, hint: str = "", *, required: bool = False) -> None:
        print(f"{status:<7} {check:<34} {hint}")
        if status != OK:
            self.non_ok = True
            if required:
                self.required_failed = True


def _have(cmd: str) -> bool:
    """``cmd`` resolves on PATH. A leaf sandbox dependency (:data:`_SANDBOX_DEPS`) is looked up
    where the leaf looks for it, on :func:`_leaf_path` (#950): a ``bwrap`` row is OK exactly
    when a claude leaf would find a ``bwrap``, the installer's trusted copy included."""
    return shutil.which(cmd, path=_leaf_path() if cmd in _SANDBOX_DEPS else None) is not None


def _leaf_path() -> str | None:
    """The ``PATH`` a claude leaf started from here gets: this process's, under the rule
    ``leaves._invoke`` applies (:func:`leaves.sandbox_path`, #950). None when this process has
    no ``PATH``: the leaf then has none either, and a lookup uses the default."""
    from . import leaves  # lazy: doctor stays import-light
    path = os.environ.get("PATH")
    return None if path is None else leaves.sandbox_path(path)


def _footprint_counts(cfg: Config) -> tuple[int, int, int]:
    """(lane, integration, orphaned-overflow) sibling-worktree counts (issue #297) — a
    cheap glob-count, never a size walk. Targets come from :func:`sweep.target_checkouts`
    so the common sibling-convention setup with NO ``[publisher.checkouts]`` entries is
    still covered (#297 review — the counts were permanently 0 there), and only overflow
    trees whose creating process is provably gone count as orphans (a live pid may be
    another process's in-flight gate read)."""
    from . import integ_tree, sweep, worktree  # lazy: doctor stays import-light
    lanes = integs = ovfs = 0
    for primary in sweep.target_checkouts(cfg):
        sibs = [p for p in primary.parent.glob(primary.name + worktree.WT_SUFFIX + "*")
                if p.is_dir()]
        ovfs += len(worktree.orphan_overflow_dirs(primary))
        lanes += sum(1 for p in sibs if worktree._OVF_SUFFIX not in p.name)
        integs += sum(1 for p in primary.parent.glob(
            primary.name + integ_tree.INTEG_INFIX + "*") if p.is_dir())
    return lanes, integs, ovfs


def _space_roots(cfg: Config, *, dev=lambda p: p.stat().st_dev) -> list[Path]:
    """One representative path per DISTINCT filesystem the harness writes on (#297
    review round 7): ``cfg.root`` plus each target checkout's PARENT directory. Lane,
    integration and overflow trees are created as SIBLINGS of the checkout — under
    ``checkout.parent`` — so when the checkout is itself a mount point, statting the
    checkout would measure the mounted filesystem while the sibling worktrees fill
    the parent's (#297 review round 9). Measuring the parent covers both: same
    filesystem in the common case, the right one when they differ. Deduped by
    ``st_dev``; an unstat-able path is kept so its row WARNs instead of vanishing.
    ``dev`` is injected for tests — real mount points can't be fabricated in a unit
    suite (the ``probe`` pattern from ``cli._suspend_inhibitor_argv``)."""
    from . import sweep  # lazy: doctor stays import-light
    roots: list[Path] = []
    seen: set[int] = set()
    for where in [cfg.root, *(p.parent for p in sweep.target_checkouts(cfg))]:
        try:
            d = dev(where)
        except OSError:
            roots.append(where)
            continue
        if d not in seen:
            seen.add(d)
            roots.append(where)
    return roots


def _quota_free_gb(where: Path, *, runner=subprocess.run) -> float | None:
    """Best-effort per-USER quota headroom (GiB) on the filesystem holding ``where``,
    or ``None`` when unknowable.

    ``shutil.disk_usage`` reports filesystem-wide free blocks — but the motivating
    #297 incident was ``EDQUOT``: a shared volume showing hundreds of free GiB while
    THIS user could no longer write (#297 review round 12). Parse linuxquota's
    ``quota -u -w --show-mntpoint --hide-device``: one row per quota'd filesystem
    (``<mountpoint> <blocks> <soft> <hard> …``, 1 KiB block units); the row whose
    mountpoint is the longest prefix of ``where`` supplies the headroom against its
    hard (else soft) limit. No ``quota`` binary, no matching row, a limit of 0 (no
    quota) or any exec/parse oddity ⇒ ``None`` — the fs-level number then stands and
    the row says quotas were not probed. ``runner`` is injected for tests (real
    quotas can't be fabricated in a unit suite)."""
    if shutil.which("quota") is None:
        return None
    try:
        proc = runner(["quota", "-u", "-w", "--show-mntpoint", "--hide-device"],
                      capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    # quota exits NON-ZERO when a limit is exceeded — the output still carries the
    # numbers, which is exactly the case this probe most needs to see.
    try:
        target = str(where.resolve())
    except OSError:
        return None
    best: tuple[int, float] | None = None  # (mountpoint length, headroom GiB)
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 4 or not parts[0].startswith("/"):
            continue  # headers / device rows / continuation lines
        mnt = parts[0]
        try:
            blocks = float(parts[1].rstrip("*"))  # '*' marks an exceeded soft limit
            soft = float(parts[2])
            hard = float(parts[3])
        except ValueError:
            continue
        limit = hard if hard > 0 else soft
        if limit <= 0:
            continue  # no quota on this filesystem
        if target == mnt or target.startswith(mnt.rstrip("/") + "/"):
            headroom = max(0.0, limit - blocks) / (1024 ** 2)  # 1 KiB blocks → GiB
            if best is None or len(mnt) > best[0]:
                best = (len(mnt), headroom)
    return best[1] if best else None


def _temp_dir() -> Path:
    """Where a run started from here puts its temporary files: ``$TMPDIR``, else ``/tmp``
    (#1261).

    Not ``tempfile.gettempdir()``: that tries each candidate by writing a file there, so with
    ``/tmp`` full it answers ``/var/tmp``, and doctor would call the full one fine. ``mktemp``
    in a gate and a leaf's CLI don't move on like that."""
    named = os.environ.get("TMPDIR")
    return Path(named or ("/tmp" if os.name == "posix" else tempfile.gettempdir()))


def _on_tmpfs(where: Path, *, mounts: Path = Path("/proc/self/mounts")) -> bool:
    """Is ``where`` on a tmpfs? The mount with the longest path above it decides, the last one
    when two share a path. False where there is no ``/proc`` to say so."""
    try:
        target = os.path.realpath(where)
        lines = mounts.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    except OSError:
        return False
    best, kind = -1, ""
    for line in lines:
        fields = line.split(" ")
        if len(fields) < 3:
            continue
        # The kernel writes a space, tab, newline or backslash in a path as `\\NNN`.
        at = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[1])
        if (target == at or target.startswith(at.rstrip("/") + "/")) and len(at) >= best:
            best, kind = len(at), fields[2]
    return kind == "tmpfs"


def _temp_space(cfg: Config) -> tuple[str, str] | None:
    """``(status, hint)`` for the filesystem a run's temporary files go to, or None when both
    its floors are 0 (#1261). Free INODES count as well as bytes: a tmpfs is limited in both,
    and runs out of inodes with half its bytes free. A filesystem that reports no inode total
    (btrfs) has no such limit."""
    floor_gb, floor_inodes = cfg.doctor_min_free_tmp_gb, cfg.doctor_min_free_tmp_inodes
    if floor_gb <= 0 and floor_inodes <= 0:
        return None
    where = "the temp directory"   # until it is known: Windows can have no usable one
    try:
        where = _temp_dir()
        if hasattr(os, "statvfs"):
            st = os.statvfs(where)
            gb = st.f_bavail * st.f_frsize / (1024 ** 3)
            inodes = st.f_favail if st.f_files else None
        else:  # Windows
            gb, inodes = shutil.disk_usage(where).free / (1024 ** 3), None
    except OSError as exc:
        return WARN, f"could not stat {where}: {exc}"
    env = ", ".join(f"{name}={os.environ[name]}" if os.environ.get(name) else f"{name} unset"
                    for name in ("TMPDIR", "CLAUDE_CODE_TMPDIR"))
    at = f"{where}{' (tmpfs)' if _on_tmpfs(where) else ''}; {env}"
    if not os.path.isdir(where) or not os.access(where, os.W_OK | os.X_OK):
        return WARN, f"not a directory this user can write: {at}"
    if not where.is_absolute():
        return WARN, ("TMPDIR is relative, so each gate and leaf reads it from its own "
                      f"directory; set an absolute path: {at}")
    low = []
    if gb < floor_gb:
        low.append(f"{gb:.1f} GiB free < {floor_gb:g} GiB threshold")
    if inodes is not None and inodes < floor_inodes:
        low.append(f"{inodes} inodes free < {floor_inodes} threshold")
    if low:
        return WARN, (f"{' and '.join(low)} at {at} — gates and leaves will fail with 'No space "
                      "left on device', whatever the patch; clear it, or set TMPDIR to a "
                      "directory on disk")
    count = "no inode limit" if inodes is None else f"{inodes} inodes"
    return OK, f"{gb:.1f} GiB, {count} free at {at}"


def _temp_grant(cfg: Config) -> tuple[str, str] | None:
    """``(status, hint)`` for whether the interactive claude leaves may use ``$TMPDIR``, or None
    when it is unset or there is no such leaf (#1261): the planner, the sign-off and act, which
    run in the project root and read its settings. Every other leaf is launched with a policy
    or a directory of its own. ``make setup`` grants ``/tmp``, and
    ``$TMPDIR`` when it is set then; a ``TMPDIR`` set later is in no
    ``additionalDirectories``. Those are read where the leaves read them: the project's two
    settings files and the user's. The project root needs no grant, being their cwd."""
    named = os.environ.get("TMPDIR")
    if not named or not any(leaf.mode == "command" and leaf.family.strip().lower() == "claude"
                            for leaf in (cfg.planner, cfg.signoff, cfg.act)):
        return None
    user = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    granted = [str(cfg.root)]
    for path in (cfg.root / ".claude" / "settings.json",
                 cfg.root / ".claude" / "settings.local.json", user / "settings.json"):
        try:
            perms = json.loads(path.read_text(encoding="utf-8")).get("permissions")
            dirs = perms.get("additionalDirectories")
        except (OSError, ValueError, AttributeError):  # absent, or not the shape it has
            continue
        granted += [d for d in dirs if isinstance(d, str) and d] if isinstance(dirs, list) else []
    target = Path(os.path.realpath(named))
    for entry in granted:
        if target.is_relative_to(os.path.realpath(cfg.root / os.path.expanduser(entry))):
            return OK, named
    return WARN, (f"{named} is in no `permissions.additionalDirectories`, so an interactive "
                  "claude leaf may not write its temporary files — run `make setup` with TMPDIR "
                  "set, or add it to .claude/settings.local.json")


# What Claude Code's Linux sandbox needs on PATH before it will actually engage. Missing any
# of these, it does not fail — it disables the sandbox and runs unconfined (#289).
# binary on PATH -> (what it is, the PACKAGE that provides it). The two differ for bubblewrap:
# the binary is `bwrap`, the package is `bubblewrap`, and `apt install bwrap` simply fails. On a
# REQUIRED row that is not a cosmetic slip — an operator who follows the hint stays blocked
# (PR #290 review). Probe the BINARY, name the PACKAGE.
_SANDBOX_DEPS = {
    "bwrap": ("bubblewrap — the leaf sandbox's jail", "bubblewrap"),
    "socat": ("the leaf sandbox's network proxy", "socat"),
}


_USERNS_FIX = ("sudo scripts/install-leaf-sandbox.sh (or make sandbox-install) — a bwrap copy "
               "with an AppArmor userns grant for that one path; or, host-wide, "
               "sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0")


def _nested_userns_probe() -> tuple[str, str]:
    """(status, hint) for: can the ``bwrap`` a claude leaf runs create the NESTED user
    namespace Claude Code's seccomp helper needs (issue #950)? Ubuntu ≥ 24.04's AppArmor
    `bwrap-userns-restrict` lets /usr/bin/bwrap make one namespace but denies capabilities
    inside a second, so every sandboxed Bash call dies on `setgroups`.

    The ``bwrap`` probed is the one a claude leaf started from here would run: looked up, as
    the leaf's own lookup does, on :func:`_leaf_path`, the ``PATH`` ``leaves._invoke`` gives
    it. A trusted copy is probed even where it is the only ``bwrap`` on that ``PATH``; a copy
    the leaf would not get (untrusted or stale) is not. Anything that keeps the probe from
    answering is MISSING: fail closed."""
    if not _have("unshare"):
        return MISSING, "could not probe: `unshare` (util-linux) not found on PATH"
    bwrap = shutil.which("bwrap", path=_leaf_path())
    if bwrap is None:
        return MISSING, "could not probe: no `bwrap` on the PATH a claude leaf gets"
    argv = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--unshare-user", "unshare", "--user", "--map-root-user", "true"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return MISSING, f"could not probe with {bwrap}: {e}"
    if proc.returncode == 0:
        return OK, ""
    why = (proc.stderr or proc.stdout or "").strip().splitlines()
    return MISSING, (f"{bwrap} cannot nest a user namespace"
                     f"{' (' + why[-1] + ')' if why else ''} — the leaf sandbox cannot start. "
                     f"Fix: {_USERNS_FIX}")


class _Reading(NamedTuple):
    """One command-mode Check leaf as its spawn reads it (:func:`_check_leaf_readings`)."""
    role: str             # "reviewer" or "advisory:<id>", as its posture row names it
    confinement: object   # the spawn's `leaves._Confinement`; None when no reason could accept it
    refused: str = ""     # why the harness will not spawn it (`leaves._LeafNotSpawned`)


def _check_leaf_readings(cfg: Config) -> list[_Reading]:
    """Every command-mode Check leaf — ``[leaves.reviewer]`` and each ``[[leaves.advisory]]`` —
    read ONCE, the way its spawn reads it (issue #917).

    Each leaf is built as the run builds it: ``run_review`` spawns ``cfg.reviewer``, and
    ``run_advisory_leaves`` builds each advisory with ``leaves._advisory_leaf``, which keeps the
    ``agent`` / ``model`` / ``effort`` keys the reading vets (:func:`_command_leaves` drops
    them). Each is then judged by ``leaves._check_leaf_confinement``, the one reading the
    spawn's ``_confine_and_seed`` acts on — never re-derived here, or doctor would judge a
    configuration Check does not use. That function prints operator warnings on stderr, so it
    runs exactly once per leaf per :func:`run`: the posture rows and :func:`_sandbox_expected`
    both read this result. A leaf the harness REFUSES (``leaves._LeafNotSpawned``) is kept with
    its reason, never propagated: doctor reports it and does not crash. One refused only for want
    of a ``posture_reason`` (``leaves._LeafUnaccepted``, #982) keeps its confinement too: its row
    names what is weaker, and that a recorded reason accepts it.

    A codex leaf's reading does not end there (#981): whether codex keeps to the policy is shown
    only by running it, which its spawn does first. So it is run here too, in a temporary
    directory as the leaf's cwd is and with the environment the leaf would get, and one that
    fails is a refused leaf: a row that says OK is never one for a leaf Check will refuse."""
    from . import leaves  # lazy: doctor stays import-light
    built = [("reviewer", cfg.reviewer)]
    for spec in cfg.advisory_leaves:
        leaf_id = spec.get("id") or "advisory"
        built.append((f"advisory:{leaf_id}", leaves._advisory_leaf(spec, "advisory", leaf_id)))
    readings: list[_Reading] = []
    for role, leaf in built:
        if leaf.mode != "command":
            continue  # a stub spawns nothing, so there is no sandbox to judge
        try:
            confinement = leaves._check_leaf_confinement(cfg, leaf)
            if confinement.codex is not None:
                with tempfile.TemporaryDirectory(prefix="pdca-doctor-") as cwd:
                    confinement.codex.prove(
                        Path(cwd), leaves._spawn_env(None, (), confinement.profile))
            readings.append(_Reading(role, confinement))
        except leaves._LeafUnaccepted as exc:
            readings.append(_Reading(role, exc.confinement, str(exc)))
        except leaves._LeafNotSpawned as exc:
            readings.append(_Reading(role, None, str(exc)))
    return readings


def _plan_review_leaves(cfg: Config) -> list[tuple[str, LeafConfig]]:
    """``(role, leaf)`` for each command-mode ``[[leaves.plan_advisory]]``, built and selected
    the way ``leaves._run_plan_advisory_leaves`` builds and selects it."""
    from . import leaves  # lazy: doctor stays import-light
    out: list[tuple[str, LeafConfig]] = []
    for spec in getattr(cfg, "plan_advisory_leaves", []):
        leaf_id = spec.get("id") or "plan-advisory"
        leaf = leaves._advisory_leaf(spec, "plan_advisory", leaf_id)
        if leaf.mode == "command":
            out.append((f"plan-advisory:{leaf_id}", leaf))
    return out


_POSTURE_REASON = "[leaves.sandbox] posture_reason"
# The read posture of every seed the harness writes (#935): a FIXED list of credential
# locations, not all of $HOME — so a row never calls it just "read-denying" (#855 sign-off).
_NAMED_MINIMUM = "named-minimum deny (#935), credential variables unset"


def _posture(cfg: Config, gaps: list[str], fix: str, ok: str) -> tuple[str, str, bool]:
    """``(status, hint, required)`` for one posture row (issue #917). With nothing weaker than
    the harness's own sandbox (``gaps`` empty) it is OK. Otherwise a REQUIRED MISSING naming
    what is weaker and both remedies — ``fix``, or a recorded reason — unless
    ``posture_reason`` records one: then a WARN quoting it, and NOT required, since
    ``_Report.row`` fails the run on any non-OK required row and the reason could never unblock
    it. ``--strict`` still escalates that WARN: a recorded reason accepts a weaker sandbox, it
    does not make the sandbox OK."""
    if not gaps:
        return OK, ok, False
    from . import leaves  # lazy: doctor stays import-light
    weaker = "; ".join(gaps)
    if reason := leaves._posture_reason(cfg):   # as the spawn reads it (#982)
        return (WARN, f"{weaker} — accepted by {_POSTURE_REASON} "
                      f"{json.dumps(reason, ensure_ascii=False)}", False)
    return MISSING, f"{weaker} — {fix}, or record why in {_POSTURE_REASON}", True


def _reviewer_vendor(cfg: Config) -> tuple[str, str, bool] | None:
    """``(status, hint, required)`` for the "reviewer vendor" row (#710), or None — no row —
    when the reviewer or the builder is a stub. ``families.same_vendor`` decides, as for a
    Check's §6 row (``assemble.reviewer_vendor_item``).

    Shaped as :func:`_posture`: the same family is a REQUIRED MISSING naming both remedies,
    unless ``same_family_reason`` records why — then a WARN quoting it, NOT required, or the
    reason could never unblock the row. Families that cannot be told apart are a WARN, never
    required. So is a builder variant or escalation rung not known to be on another family than
    the reviewer, while the base builder is: §6 goes by the builder that ran, so each rung is
    read as Do builds it (``leaves._leaf_from_spec``). Otherwise OK, whatever reason is set."""
    from . import families, leaves  # lazy: doctor stays import-light
    rev, bld = cfg.reviewer, cfg.builder
    if rev.mode != "command" or bld.mode != "command":
        return None

    def named(family: str) -> str:
        return f"family '{str(family or '').strip() or 'unset'}'"
    rev_fam = named(families.reviewer_family(rev.family))
    same = families.same_vendor(rev.family, bld.family)
    if same is None:
        return (WARN, f"cannot tell whether the reviewer ({rev_fam}) and the builder "
                      f"({named(bld.family)}) are different vendors — set a known `family` on "
                      "[leaves.builder] and [leaves.reviewer]; until then each Check records a "
                      "§6 row saying so", False)
    if same:
        both = f"reviewer and builder are both {rev_fam}, so Check's review is not independent"
        key = "[leaves.reviewer] same_family_reason"
        reason = cfg.reviewer_same_family_reason   # `Config.load` reads anything unusable as ""
        if reason:
            return (WARN, f"{both} — accepted by {key} {json.dumps(reason, ensure_ascii=False)}; "
                          "each Check records a §6 row saying so", False)
        return (MISSING, f"{both} (ADR-0005) — give [leaves.reviewer] a different `family` and "
                         f"argv, or record why in {key}", True)
    rungs = []
    for kind, specs in (("builder_variant", cfg.builder_variants),
                        ("builder_escalation", cfg.builder_escalation)):
        for i, spec in enumerate(specs):
            rung = leaves._leaf_from_spec(spec, bld)
            other = families.same_vendor(rev.family, rung.family) is False
            if rung.mode == "command" and not other:
                rungs.append(f"[[leaves.{kind}]] {spec.get('id') or spec.get('model') or i} "
                             f"({named(rung.family)})")
    if rungs:
        return (WARN, f"not every builder Do may run is known to be another vendor than the "
                      f"reviewer ({rev_fam}): {', '.join(rungs)} — a bundle built there gets a "
                      "§6 row saying so", False)
    return OK, f"reviewer {rev_fam}, builder {named(bld.family)}", False


def _check_leaf_posture(cfg: Config, reading: _Reading) -> tuple[str, str, bool]:
    """The posture row of one Check reviewer or advisory, from its spawn's reading (#917). One
    the harness does not confine is not run until ``posture_reason`` accepts it (#982), and the
    row says so."""
    if reading.confinement is None:
        # It never runs, so there is no posture to accept: required, whatever the reason says.
        return (MISSING, f"not spawned: {reading.refused} — the harness will not run it until "
                         f"that is fixed, and {_POSTURE_REASON} cannot accept a leaf with no "
                         "sandbox at all", True)
    c = reading.confinement
    confined = c.confined or c.codex is not None   # by the seeded policy, or codex's own (#981)
    # The seed's own rule (`leaves._seed_sandbox_settings`): a leaf confined by it always takes
    # the exemption, another only on a family with a `settings_scope_argv`. codex never does.
    exempted = bool(cfg.leaf_unsandboxed_commands) and bool(
        c.confined or c.profile.settings_scope_argv)
    # `leaves._sandbox_argv` appends the spawn profile's `network_argv`: codex's opens its whole
    # network layer, and the built-in profiles a leaf confined by the seed spawns with have none.
    # The seeded domain grants (`allowedDomains`, …) are domain-scoped, not a widening.
    network = bool(cfg.leaf_network_access and c.profile.network_argv)
    gaps = []
    if not confined:
        gaps.append("not confined, so no read deny the sandbox enforces ("
                    + ("its argv is not a shape the harness confines" if c.deny_always
                       else f"a {c.profile.name} leaf reads none of the seeded policy") + ")"
                    + (", and Check will not run it" if reading.refused else ""))
    if exempted:
        gaps.append("`unsandboxed_commands` runs its named commands outside the sandbox, where "
                    "they can read your credentials")
    if network:
        gaps.append("`network_access` opens its socket/network layer for every command")
    widening = [key for key, on in (("unsandboxed_commands", exempted),
                                    ("network_access", network)) if on]
    fix = ("run it as a confined claude or codex leaf (docs 05, the leaf sandbox)" if not confined
           else "drop `" + "` and `".join(widening) + "`")
    return _posture(cfg, gaps, fix, ok=f"confined ({c.profile.name} profile): {_NAMED_MINIMUM}, "
                                       "nothing widened")


def _plan_leaf_posture(cfg: Config, leaf: LeafConfig) -> tuple[str, str, bool]:
    """The posture row of one plan advisory (#917). Its runner seeds the minimal plan policy,
    #935's deny included, exactly when the family has a ``settings_scope_argv``
    (``leaves._seed_plan_sandbox_settings``); it never takes a ``[leaves.sandbox]`` grant.

    That seed holds only inside the harness's trust boundary, the environment
    ``leaves._unconfinable_env`` reads: ``CLAUDE_CODE_RESTRICTED`` stops Claude Code loading
    the seeded project settings, and ``NODE_OPTIONS`` hands node options the harness does not
    read. A Check leaf is refused there (``leaves._check_leaf_confinement``), but the plan
    runner spawns its leaf in this process's environment regardless. So that row is never OK:
    it is MISSING and required whatever ``posture_reason`` says, as the refused Check leaf's
    is. The fix is to unset the variable, not to accept a seed that does not hold."""
    from . import leaves  # lazy: doctor stays import-light
    profile = cfg.profile(leaf)
    if profile.settings_scope_argv and (outside := leaves._unconfinable_env(os.environ)):
        return (MISSING, f"plan seed not in force: {outside} — the plan runner spawns it "
                         f"regardless, and {_POSTURE_REASON} cannot accept that", True)
    gaps = [] if profile.settings_scope_argv else [
        f"not confined, so no read deny the sandbox enforces (a {profile.name} plan reviewer "
        "gets no plan seed)"]
    return _posture(cfg, gaps, "run it as a claude plan reviewer",
                    ok=f"plan seed ({profile.name} profile): {_NAMED_MINIMUM}, "
                       "no [leaves.sandbox] grant")


def _sandbox_expected(cfg: Config, readings: list[_Reading]) -> bool:
    """True iff the harness will actually SEED a sandbox that a leaf it spawns must START — so a
    missing dependency is a false security claim, not merely an absent feature.

    A Check reviewer or advisory is judged by ``readings``, its spawn's own reading
    (:func:`_check_leaf_readings`, taken once per :func:`run` and shared with the posture
    rows). Since #936 every one CONFINED by the seed is seeded `enabled` + `failIfUnavailable`
    unconditionally (`leaves._seed_sandbox_settings`), exemption or not, so it refuses to start
    without these dependencies — this used to wait for an exemption, and said nothing for a
    reviewer that could not start (#917). An UNCONFINED one is seeded them only for a
    `[leaves.sandbox] unsandboxed_commands` exemption on a family with a `settings_scope_argv`,
    the rule before #936, whether or not a reason accepts running it yet (#982): recording one is
    a way out its row offers. gemini has none, so it never counts. Nor does codex, whose policy is
    not the seed's (#981): the proof of it shows that codex's own sandbox starts
    (:func:`_check_leaf_readings`). A leaf the harness REFUSES (`leaves._LeafNotSpawned`) is
    never spawned and has no sandbox to start: it does not count, and its own required posture
    row fails the run instead.

    Two earlier signals were WRONG, and both are gone (PR #290 review):

    * the project's own `.claude/settings.json` `sandbox.enabled` predicted nothing about a
      leaf. The leaf runs from a **temp cwd**, so it never loads the project's settings at all —
      only the file the harness seeds there. Reading it told the operator to install bwrap/socat
      for a leaf sandbox that was never going to exist.
    * ignoring the family made the rows fire for a **codex** reviewer, whose exemption
      `_seed_sandbox_settings` REFUSES (it cannot be bounded) and whose sandbox is its own —
      demanding claude's dependencies for a run that never uses them, as a REQUIRED failure.

    The operator's own ambient sandbox (their user-scope `~/.claude/settings.json`) is theirs,
    not the harness's claim, so it is not checked here.

    Plan-advisory leaves count UNCONDITIONALLY (#301 review round 8): their runner seeds
    a MINIMAL fail-closed sandbox (`_seed_plan_sandbox_settings` — enabled, no Check
    grants) for every confinable family, with no `[leaves.sandbox]` exemption involved —
    so a claude-family plan reviewer needs the dependencies even when no exemption is
    configured (the seeded `failIfUnavailable` makes the leaf REFUSE without them).

    So does a claude Do BUILDER (#1054, :func:`_builder_sandbox_expected`): the driver seeds it
    the same fail-closed sandbox, unless ``[leaves.builder] sandbox = false``. And a claude
    PUBLISHER (#929), unless ``[leaves.publisher] sandbox = false``: publish does not start it on
    a host whose sandbox cannot. One its own row refuses counts too: fixing that row is not all
    it needs.
    """
    leaves_map = _command_leaves(cfg)
    if any(cfg.profile(leaf).settings_scope_argv
           for role, leaf in leaves_map.items() if role.startswith("plan-advisory:")):
        return True
    if _builder_sandbox_expected(cfg, leaves_map) or _publisher_sandbox_expected(cfg):
        return True
    exempt = bool(getattr(cfg, "leaf_unsandboxed_commands", None))
    return any(c.confinement is not None
               and (c.confinement.confined
                    or (exempt and bool(c.confinement.profile.settings_scope_argv)))
               for c in readings)


def _builder_sandbox_expected(cfg: Config, leaves_map: dict[str, LeafConfig]) -> bool:
    """Whether a Do builder a real run may spawn — ``[leaves.builder]``, a routed variant or an
    escalation rung (``leaves_map``, :func:`_command_leaves`) — is a claude one the driver runs
    under its seeded, fail-closed sandbox (#1054): Do then refuses to start it without the
    sandbox's dependencies. Not with ``[leaves.builder] sandbox = false``. Read as Do reads
    it (``leaves._builder_sandboxed``): a :class:`Config` field, its default set where a
    Config is made, so no second default here could tell doctor otherwise than Do."""
    if not cfg.builder_sandbox:
        return False
    return any(cfg.profile(leaf).name == "claude" for role, leaf in leaves_map.items()
               if role == "builder" or role.startswith(("variant:", "escalation:")))


def _publisher_sandbox_expected(cfg: Config) -> bool:
    """Whether publish runs its leaf under the claude publisher's sandbox policy (#929), read as
    the spawn reads it (``publisher_confine._publisher_unconfined``)."""
    from . import publisher_confine  # lazy: doctor stays import-light
    return (cfg.publisher.mode == "command"
            and not publisher_confine._publisher_unconfined(cfg))


def _publisher_posture(cfg: Config) -> tuple[str, str, bool] | None:
    """``(status, hint, required)`` for the "publisher sandbox" row (#929), or None, no row, for a
    stub. A confined publisher is a REQUIRED MISSING when its argv, the flow's environment or the
    tracked settings would stop it, with publish's own reason
    (``publisher_confine._publisher_refusal``): what the host needs is the leaf sandbox rows'
    to say. One that runs unconfined, by the opt-out or its family, is a WARN naming which. On
    macOS the row says that nothing here has shown the sandbox to hold there."""
    from . import publisher_confine  # lazy: doctor stays import-light
    if cfg.publisher.mode != "command":
        return None
    if unconfined := publisher_confine._publisher_unconfined(cfg):
        return (WARN, f"runs unconfined: {unconfined} — what it runs can read the keys in your "
                      "environment and your credential files (docs 03, STOP discipline)", False)
    if why := publisher_confine._publisher_refusal(cfg):
        return (MISSING, f"publish will not start it: {why} — or set [leaves.publisher] "
                         "sandbox = false to run it unconfined", True)
    unproven = ("; unproven on macOS: no host check here, and nobody has shown the sandbox to hold "
                "there" if sys.platform == "darwin" else "")
    return (OK, "confined: what it runs and reads gets neither your environment, but for a short "
                "keep-list, nor the credential files the policy names (docs 03, STOP discipline)"
                + unproven, False)


def _auth_probe(family: str) -> tuple[str, str] | None:
    """A best-effort per-family credential probe: (status, hint), or ``None`` when
    the binary's presence is all that can be checked. Never spends a model call."""
    if family == "claude":
        home = Path.home()
        if (home / ".claude" / ".credentials.json").exists() or (home / ".claude.json").exists():
            return None
        return (WARN, "no claude credentials found — run 'claude' once interactively")
    if family == "codex":
        rc = subprocess.run(["codex", "login", "status"],
                            capture_output=True).returncode
        if rc != 0:
            return (UNAUTH, "run 'codex login' (or export OPENAI_API_KEY)")
        return None
    return None


def _command_leaves(cfg: Config) -> dict[str, LeafConfig]:
    """Every command-mode leaf by role name, including advisory/variant/escalation
    specs — the full set of CLIs a real run may spawn.

    Variant/escalation specs INHERIT mode/argv/family from ``[leaves.builder]`` when
    they omit them (``select_builder`` / ``_leaf_from_spec``): a spec that leaves
    ``mode`` unset is stored as ``""`` yet runs as a *command* if the default builder
    is one. Resolve the EFFECTIVE values here — otherwise a routed/escalated builder
    with its own ``argv`` (a different binary) is never checked, so ``--strict`` can
    pass while the real Do attempt later dies on that missing CLI. Advisory leaves
    have no builder inheritance (their stored default mode is ``stub``)."""
    named = {"builder": cfg.builder, "reviewer": cfg.reviewer, "planner": cfg.planner,
             "signoff": cfg.signoff, "publisher": cfg.publisher, "act": cfg.act,
             # The sizer (#320) is a real command leaf the Plan beat spawns; omitting it
             # let `--strict` pass while the advisory later died on a missing CLI.
             "sizer": getattr(cfg, "sizer", LeafConfig()),
             # `pdca split` spawns this like any other command leaf; omitting it let
             # --strict pass while the split later died on a CLI nobody had installed.
             "splitter": getattr(cfg, "splitter", LeafConfig())}
    out = {role: leaf for role, leaf in named.items()
           if leaf.mode == "command" and leaf.argv}
    # (kind, specs, base) — base is the leaf an omitted field inherits from (None ⇒
    # no inheritance: advisory's own mode/argv/family). Plan advisories (#301) are
    # command leaves a real run spawns too — omitting them let --strict pass while the
    # Plan beat later died on the missing CLI (#301 review).
    for kind, specs, base in (("advisory", cfg.advisory_leaves, None),
                              ("plan-advisory", getattr(cfg, "plan_advisory_leaves", []), None),
                              ("variant", cfg.builder_variants, cfg.builder),
                              ("escalation", cfg.builder_escalation, cfg.builder),
                              # Sizer escalations inherit from [leaves.sizer] the same way
                              # builder escalations inherit from [leaves.builder], so a
                              # spec naming a different binary must be resolved too.
                              ("sizer-escalation", getattr(cfg, "sizer_escalation", []),
                               getattr(cfg, "sizer", None))):
        for i, spec in enumerate(specs):
            mode = spec.get("mode") or (base.mode if base else "stub")
            argv = list(spec.get("argv") or (base.argv if base else []))
            family = spec.get("family") or (base.family if base else "")
            if mode == "command" and argv:
                label = f"{kind}:{spec.get('id') or spec.get('model') or i}"
                out[label] = LeafConfig(mode="command", family=family, argv=argv)
    return out


#: systemd's byte suffixes (base 1024), as ``config.memory_max_value`` accepts them.
_BYTE_SUFFIX = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40, "P": 1 << 50,
                "E": 1 << 60}


#: Where :func:`_host_ram` reads the host's RAM (Linux).
_MEMINFO = Path("/proc/meminfo")


def _host_ram() -> int | None:
    """Physical RAM in bytes (``/proc/meminfo`` ``MemTotal``), or None where it cannot be read."""
    try:
        for line in _MEMINFO.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _cap_bytes(bound: str, ram: int) -> int:
    """A validated leaf memory bound (``"16G"``, ``"512M"``, ``"1000T"``, ``"50%"`` of
    ``ram``) in bytes. ``bound`` is non-empty and passed ``config.memory_max_value``."""
    if bound.endswith("%"):
        return int(ram * float(bound[:-1]) / 100)
    unit = _BYTE_SUFFIX.get(bound[-1].upper(), 1)
    return int(float(bound[:-1] if unit > 1 else bound) * unit)


def _check_leaf_budget(cfg: Config, ram: int | None) -> tuple[str, str] | None:
    """``(status, detail)`` for the concurrent Check leaves' memory budget (#1043), or None
    — no row — when no round fans out, so an instance that never opted in reads (and
    ``--strict``s) exactly as before.

    It has no bundle, so it cannot apply ``when``, and it cannot know which leaves a resumed
    round (#369) still has to run. So it counts an upper bound instead: the widest set of
    leaves that some round can run side by side. That is the command-mode reviewer, and
    every command-mode advisory leaf that can run beside another leaf, once per id. Under
    ``[leaves.advisory_selection] mode = "vendor-complement"`` (one advisory per round) it
    is the largest-bounded advisory leaf.

    Under the default selection, leaves that share an id never run together: they share one
    artifact and error log, so a round that selects two of them runs one leaf at a time,
    and a resumed round is due all of them or none. A leaf that no round can select without
    another leaf of its id (``leaves._selected_with``: that one has no ``when``, or looks in
    the same field for part of what this one looks for) therefore never runs beside another
    leaf, and neither it nor its bound is counted: two leaves with one id and no ``when``,
    or a conditional ``memory_max = "off"`` leaf beside an unconditional one of its id. Any
    other leaf runs beside the rest in a round that selects it alone of its id, so the
    largest bound among those stands for the id. The other ids can also run together in a
    resumed round that finds a shared id done. With ``dup``, ``dup``, ``x``, ``y``, a
    resume after the reviewer and ``dup`` ran runs ``x`` and ``y`` together.

    How many of those run at once is the runner's own rule (``leaves._check_width``): an
    interactive reviewer keeps every round to one leaf at a time, so it gets no row, and so
    does a set of one. Per lane the ``width`` largest bounds can run at once; times
    ``lanes``, that must fit in RAM. A leaf counts as bounded only if the host can enforce
    its bound (``leaves._memory_cap_prefix``, the probe the spawn itself uses): without a
    ``systemd-run --user --scope`` it runs unbounded, and then nothing bounds the total."""
    from . import leaves  # lazy: doctor stays import-light
    if leaves._configured_width(cfg) == 1:
        return None  # before any leaf is read: not opted in, nothing printed, not even a note
    complement = cfg.advisory_selection.get("mode") == "vendor-complement"
    specs = cfg.advisory_leaves
    ids = [spec.get("id") or "advisory" for spec in specs]
    advisory: dict[str, list[LeafConfig]] = {}  # the command-mode leaves counted, by id
    for n, (spec, leaf_id) in enumerate(zip(specs, ids)):
        leaf = leaves._advisory_leaf(spec, "advisory", leaf_id)
        if leaf.mode != "command":
            continue  # a stub spawns nothing
        if not complement and any(m != n and ids[m] == leaf_id
                                  and leaves._selected_with(spec, specs[m])
                                  for m in range(len(specs))):
            continue  # never selected without another leaf of its id: never beside one
        advisory.setdefault(leaf_id, []).append(leaf)
    reviewer = cfg.reviewer.mode == "command"
    # One id per leaf counted, so no duplicate id is left for the rule to collapse on.
    width, _why = leaves._check_width(
        cfg, int(reviewer) + (min(1, len(advisory)) if complement else len(advisory)), [])
    if width <= 1:
        return None
    knob = f"[driver].check_leaf_concurrency = {getattr(cfg, 'check_leaf_concurrency', 1)!r}"
    if ram is None:
        return WARN, (f"{knob}, but host RAM is unknown (no /proc/meminfo) — cannot check "
                      "the concurrent leaves' memory bounds against it")

    def bound_of(leaf_id: str, leaf: LeafConfig) -> tuple[str, int | None, str]:
        """(leaf, its bound in bytes — or None, and why it has none it can enforce)"""
        bound = leaves._leaf_memory_bound(leaf, cfg)
        if not bound or bound.lower() == "infinity":
            return leaf_id, None, "no memory_max"
        if not leaves._memory_cap_prefix(leaf, cfg):
            return leaf_id, None, (f"memory_max {bound!r} unenforceable here (no usable "
                                   "`systemd-run --user --scope`)")
        return leaf_id, _cap_bytes(bound, ram), ""

    def largest(cap: tuple[str, int | None, str]) -> float:  # unbounded is the largest
        return float("inf") if cap[1] is None else cap[1]

    caps = [bound_of("reviewer", cfg.reviewer)] if reviewer else []
    pool = [max((bound_of(leaf_id, leaf) for leaf in group), key=largest)
            for leaf_id, group in advisory.items()]
    caps += [max(pool, key=largest)] if complement and pool else pool
    unbounded = [f"{name} ({why})" for name, b, why in caps if b is None]
    if unbounded:
        return WARN, (f"{knob} runs {width} Check leaves at once, but "
                      f"{'; '.join(unbounded)} — nothing bounds the concurrent total. Set "
                      "[driver].leaf_memory_max or each leaf's memory_max")
    gib = 1 << 30
    per_lane = sum(sorted((b for _, b, _ in caps if b is not None), reverse=True)[:width])
    total = per_lane * max(1, cfg.lanes)
    detail = (f"{knob}: {width} at once, {per_lane / gib:.1f} GiB per lane × "
              f"{cfg.lanes} lane(s) = {total / gib:.1f} GiB of {ram / gib:.1f} GiB RAM")
    if total > ram:
        return WARN, (f"{detail} — lower check_leaf_concurrency, [driver].lanes or a "
                      "leaf's memory_max, or systemd-oomd may kill the run")
    return OK, detail


def _expand_checks(specs: list[dict], lanes: int) -> list[dict]:
    """Materialize the [[doctor.checks]] rows to run, in declared order.

    A row with ``per_lane = true`` is a TEMPLATE expanded once per driver lane —
    ``{lane}`` → 0..lanes-1 and ``{lanes}`` → the count — so ``[driver].lanes``
    drives the lane-worktree checks without the instance hardcoding a count (and
    it yields NOTHING when lanes ≤ 1, matching serial mode's base-only worktrees).
    ``{lanes}`` is substituted in every row (e.g. a hint's ``LANES={lanes}``).
    A row needs a non-empty ``cmd``; ``id`` defaults to the cmd."""
    def _sub(value, lane):
        if not isinstance(value, str):
            return value
        value = value.replace("{lanes}", str(lanes))
        return value.replace("{lane}", str(lane)) if lane is not None else value

    def _row(spec: dict, lane) -> dict:
        out = {k: _sub(v, lane) for k, v in spec.items()}
        out.setdefault("id", out.get("cmd", "?"))
        return out

    rows: list[dict] = []
    for spec in specs:
        if not spec.get("cmd"):
            continue
        if spec.get("per_lane"):
            rows.extend(_row(spec, k) for k in range(max(0, lanes) if lanes > 1 else 0))
        else:
            rows.append(_row(spec, None))
    return rows


def probe(cmd: str, cfg) -> int:
    """Run ONE detect ``cmd`` exactly the way :func:`run` runs a ``[[doctor.checks]]``
    row — shell, project root, exit 0 ⇒ present. The single probe implementation every
    consumer shares (:func:`run`, the Plan-exit guard's :func:`failing_dependencies`
    (#340), the Do-exit adjudication in :mod:`~pdca_harness.dependency_halt` (#341)),
    so "what it means to probe a row" cannot drift apart."""
    return subprocess.run(cmd, shell=True, capture_output=True, cwd=cfg.root).returncode


def registered_ids(cfg: Config) -> set[str]:
    """Lower-cased ids of ``[[doctor.checks]]`` rows that would actually **run** (issue #263).

    A row registers a dependency only if it can DETECT it. ``_expand_checks`` skips any row
    without a non-empty ``cmd``, so ``[[doctor.checks]] id = "protoc"`` alone runs no check —
    it must not be allowed to silence the unregistered-dependency §6 blocker while no
    preflight ever exists (PR #269 review). ``id`` defaults to ``cmd``, matching
    ``_expand_checks``'s own default.

    Rows are read from disk, not from the ``Config`` snapshot, so a row registered *during*
    the run (by the Plan beat, or by the human pasting the builder's proposal) counts.
    """
    return {
        str(row.get("id") or row["cmd"]).strip().lower()
        for row in cfg.current_doctor_checks()
        if str(row.get("cmd") or "").strip()
    }


def unregistered_dependencies(brief_path, cfg) -> list[str]:
    """Brief-declared external dependencies with no registered ``[[doctor.checks]]`` row.

    The principle (#263): when a change needs something a human must install or provide,
    the system must REGISTER it — a row with a detect ``cmd`` and an install ``hint`` —
    rather than let it surface mid-cycle as a cryptic build failure.

    A pure function of ``brief.md`` + ``pdca.toml``, and **not a judgment call**: it is set
    membership. That is what lets the Plan-exit policy block on it where the size advisory
    can only warn (#333/#321).

    :func:`registered_ids` owns what "registered" means — a row that would actually RUN
    (it has a detect ``cmd``), read from ``pdca.toml`` as it stands NOW rather than from
    the snapshot the run opened with, because Plan and Do both add rows mid-cycle (PR #269
    review). That is also what makes the Plan-exit hold self-clearing: register the row and
    the next beat proceeds, with no replan.

    Lives here rather than in ``assemble`` (#333) so the Plan-exit check and the Check-time
    backstop cannot drift apart; ``assemble`` imports this module already.
    """
    from . import brief as _brief  # local: brief has no dependency on doctor
    registered = registered_ids(cfg)
    return [
        f"external dependency `{token}` is declared in the brief but has no matching "
        f"[[doctor.checks]] row — register a detect cmd + install hint in pdca.toml, or "
        f"annotate it `(no-check: …)` if nothing can detect it"
        for token in _brief.external_dependency_tokens(brief_path)
        if token.strip().lower() not in registered
    ]


def failing_dependencies(brief_path, cfg) -> list[str]:
    """Brief-named registered dependencies whose detect ``cmd`` exits non-zero (#340).

    #333 forces *registration* — every checkable token must name a ``[[doctor.checks]]``
    row — but nothing executed the row: :func:`registered_ids` only requires a non-empty
    ``cmd``, so a planner could discharge every check on a machine where the dependency
    is absent, and the only remaining detector was the builder's own mid-cycle
    self-report — the actor most tempted to work around the gap silently. This runs the
    detect ``cmd`` of **exactly the rows the brief's backticked tokens name** — a
    registered row the brief does not name is never executed, so an instance's wider
    doctor inventory is not a tax on every bundle — and reports each non-zero exit
    together with the row's own ``hint``.

    Same sharing rationale as :func:`unregistered_dependencies`: the Plan-exit probe and
    any later consumer (#341 reuses it at Do exit) must not drift apart. Rows come from
    :meth:`~pdca_harness.config.Config.current_doctor_checks` — ``pdca.toml`` as it is on
    disk NOW, not the run's snapshot — so a row registered during the Plan beat is probed
    in the same pass, and each ``cmd`` runs exactly the way :func:`run` runs a row
    (shell, project root, exit 0 ⇒ present). Matching mirrors :func:`registered_ids`:
    the raw row's ``id`` (default: its ``cmd``), case-insensitive.

    Detect cmds therefore run on every beat the pre-dispatch policy is consulted, not
    just on an explicit ``pdca doctor`` — they must stay cheap and side-effect-free (the
    ``[[doctor.checks]]`` config comment carries that expectation). Probing is
    machine-scoped by design, and that is the correct scope, not a compromise: the
    builder runs on this same host.
    """
    from . import brief as _brief  # local: brief has no dependency on doctor
    wanted = {t.strip().lower() for t in _brief.external_dependency_tokens(brief_path)}
    if not wanted:
        return []
    failed: list[str] = []
    for row in cfg.current_doctor_checks():
        cmd = str(row.get("cmd") or "").strip()
        if not cmd:
            continue  # not registered — `registered_ids` skips it for the same reason
        rid = str(row.get("id") or cmd).strip()
        if rid.lower() not in wanted:
            continue  # ONLY the rows the brief names run (#340's definition of done)
        rc = probe(cmd, cfg)
        if rc != 0:
            hint = str(row.get("hint") or "").strip() or "the row has no hint — add one"
            failed.append(f"external dependency `{rid}` is registered but absent on this "
                          f"host — its detect cmd (`{cmd}`) exited {rc}; hint: {hint}")
    return failed


# The secret guard (.secret-guard/activate.sh, .pre-commit-config.yaml). The harness commits
# into the instance repo (records, reverts) and into each target checkout (publish), as the
# user running the driver, so the guard only protects those commits where that user activated
# it. Doctor does not re-implement the guard's rules: it runs the default branch's reviewed
# activation script in a throwaway shared copy of the clone and compares every artifact it
# writes, byte for byte, with the clone's own, so drift, a stale version or a modified hook,
# runner or policy all show up as a difference. There are two exceptions, both rules on the
# clone's own core.hooksPath that the copy cannot see, so doctor applies them: activation's
# newline rule (checked first, as activation does) and its worktree rule (_worktree_divergence),
# since that copy has no worktrees.
GUARD_SCRIPT = ".secret-guard/activate.sh"
GUARD_ACTIVATE = ('s=$(PATH=/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin git show '
                  'refs/remotes/origin/HEAD:.secret-guard/activate.sh) && /bin/sh -c "$s" activate')
_GUARD_REQ = 'exec "$(git rev-parse --path-format=absolute --git-common-dir)/secret-guard-run" "$@"'
# What activation writes into the git directory (the hook only without core.hooksPath).
_GUARD_ARTIFACTS = ("secret-guard-run", "secret-guard.yaml", "secret-guard-gitleaks.toml",
                    "secret-guard-pre-commit")
_GIT_CLEAN_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


def _git_raw(repo: Path, *args: str, env: dict | None = None) -> str | None:
    """``git -C repo args`` stdout, unstripped, or None when git fails."""
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    return r.stdout if r.returncode == 0 else None


def _git_bytes(repo: Path, *args: str) -> bytes | None:
    """``git -C repo args`` stdout as the bytes Git wrote, or None when git fails. Unlike
    ``_git_raw``, nothing is decoded or newline-translated, so a value compares literally."""
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def _printable_path(path: Path | str) -> str:
    """``path`` for a hint, escaped where a terminal would not show it as written: a byte that
    is not UTF-8 as ``\\xNN``, a control or format character by the rule of handoff's
    ``_printable`` (``\\r``, ``\\x1b``, ``\\u202e``). Printing the row then cannot fail on a
    name, and a name cannot hide or forge a line of the report. A ``str`` is escaped as written,
    never re-parsed as a ``Path`` (which would turn ``./hooks/`` into ``hooks``)."""
    text = os.fsencode(path).decode("utf-8", "backslashreplace")
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                   for c in text)


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _in_work_tree(path: Path) -> bool:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_CLEAN_ENV}
    target = path if path.is_dir() else path.parent
    return (_git_raw(target, "rev-parse", "--is-inside-work-tree", env=env) or "").strip() == "true"


def _crosses_work_tree(path: Path) -> bool:
    """True when ``path`` passes through a work tree a branch controls. Symlinks are followed
    one hop at a time, as activation's ``chain_unsafe`` does: the place each link sits, every
    directory crossed (also on the way to ``..``) and the final target are checked, so a chain
    such as ``outside -> checkout/link -> outside`` is caught. Unfollowable: treated as inside."""
    p = path if path.is_absolute() else Path.cwd() / path
    for _ in range(40):
        prefix, link, rest = Path(p.anchor), None, ()
        parts = p.parts[1:]
        for i, part in enumerate(parts):
            prefix = prefix / part
            if prefix.is_symlink():
                if _in_work_tree(prefix.parent):
                    return True
                link, rest = prefix, parts[i + 1:]
                break
            if part != ".." and prefix.is_dir() and _in_work_tree(prefix):
                return True
        if link is None:
            return _in_work_tree(p.resolve())
        try:
            target = Path(os.readlink(link))
        except OSError:
            return True
        p = (target if target.is_absolute() else link.parent / target).joinpath(*rest)
    return True


def _repo_worktrees(repo: Path) -> list[Path]:
    """The physical paths of ``repo``'s worktrees (bare entries excluded)."""
    listing = _git_raw(repo, "worktree", "list", "--porcelain") or ""
    roots = []
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        path = next((ln[9:] for ln in lines if ln.startswith("worktree ")), None)
        if path and "bare" not in lines:
            roots.append(Path(path).resolve())
    return roots


def _in_repo_worktrees(path: Path, roots: list[Path], git_dir: Path) -> bool:
    """``path`` (as written, each prefix, or resolved) lies in one of ``roots`` outside the
    git directory: a checkout of this repository a branch can rewrite."""
    def inside(p: Path) -> bool:
        try:
            real = p.resolve()
        except OSError:
            return True
        if real == git_dir or git_dir in real.parents:
            return False
        return any(real == root or root in real.parents for root in roots)
    prefix = Path(path.anchor)
    for part in path.parts[1:]:
        prefix = prefix / part
        if prefix.is_symlink() and inside(prefix.parent):
            return True
    return inside(path)


def _hooks_path_at(repo: Path, *git_dir: str) -> bytes | None:
    """The effective core.hooksPath at ``repo`` (or through the ``--git-dir=<dir>`` given), read
    as activation's ``get_hooks_path`` reads it: None when ``config --get`` fails (unset), else
    the bytes ``config --path`` prints minus exactly one trailing newline (b"" if that fails)."""
    if _git_bytes(repo, *git_dir, "config", "--get", "core.hooksPath") is None:
        return None
    value = _git_bytes(repo, *git_dir, "config", "--path", "core.hooksPath") or b""
    return value.removesuffix(b"\n")


def _worktree_divergence(repo: Path, common: Path) -> list[Path]:
    """The git directories whose worktree resolves core.hooksPath differently from ``repo``, so
    Git there would not run the guard: activation's worktree rule. As activation does, each is
    read through its own git directory, so a per-worktree setting, an includeIf "gitdir:" or
    "onbranch:" and a moved or missing checkout all count. The directories are the ones
    activation reads: the common directory ``common`` (not when the main worktree is bare) and
    every ``worktrees/<name>`` entry with a ``gitdir`` file, dot-prefixed names included. Equal
    means written equally, byte for byte. Empty when the value here is set but empty or
    unreadable: activation stops before this rule then, and the row's empty-path check reports
    it."""
    ref = _hooks_path_at(repo)
    if ref == b"":
        return []
    # The main worktree's record, as activation's awk reads it: up to the first empty line.
    listing = _git_bytes(repo, "worktree", "list", "--porcelain", "-z") or b""
    main = listing.replace(b"\0", b"\n").split(b"\n\n", 1)[0].split(b"\n")
    try:
        entries = sorted((common / "worktrees").iterdir())
    except OSError:
        entries = []
    dirs = [] if b"bare" in main else [common]
    dirs += [a for a in entries if os.path.isfile(a / "gitdir")]
    # ref is never b"" here, so this is activation's test: both unset (None), or both set to
    # the same non-empty value.
    return [a for a in dirs if _hooks_path_at(repo, f"--git-dir={a}") != ref]


def _remote_head_current(repo: Path, rev: str) -> bool | None:
    """Whether ``rev`` (the cached refs/remotes/origin/HEAD) is still the remote's HEAD:
    True/False, or None when the remote cannot be asked (offline, no access)."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "ls-remote", "origin", "HEAD"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return r.stdout.split()[0] == rev


def _dry_activation(repo: Path, rev: str, script: str) -> tuple[Path, Path] | str:
    """Run the reviewed ``script`` in a throwaway shared copy of ``repo`` at ``rev`` (default
    hooks, no global or system git config). Returns ``(tmpdir, git_dir)`` holding the
    expected artifacts, or the failure text."""
    try:
        tmp = Path(tempfile.mkdtemp(prefix="pdca-guard-"))
    except OSError as exc:
        return f"no temporary directory ({exc})"
    copy = tmp / "copy"
    env = {k: v for k, v in os.environ.items() if k not in _GIT_CLEAN_ENV}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", SECRET_GUARD_REF="HEAD")
    steps = (["git", "clone", "-q", "--shared", "--no-checkout", str(repo), str(copy)],
             ["git", "-C", str(copy), "update-ref", "--no-deref", "HEAD", rev])
    try:
        for argv in steps:
            r = subprocess.run(argv, capture_output=True, text=True, env=env)
            if r.returncode != 0:
                shutil.rmtree(tmp, ignore_errors=True)
                return (r.stderr or "git failed").strip()
        r = subprocess.run(["/bin/sh", "-c", script, "activate"], cwd=copy,
                           capture_output=True, text=True, env=env)
    except OSError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        return str(exc)
    if r.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        return (r.stderr or r.stdout or "activation failed").strip().splitlines()[-1]
    return tmp, copy / ".git"


def secret_guard_status(repo: Path) -> tuple[str, str] | None:
    """``(status, hint)`` for the secret guard in the clone at ``repo``; None when ``repo`` is
    not a git checkout or ships no guard (nothing to activate)."""
    common = _git_bytes(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        return None
    rev = (_git_raw(repo, "rev-parse", "--verify", "--quiet",
                    "refs/remotes/origin/HEAD^{commit}") or "").strip()
    if not rev:
        if _git_raw(repo, "cat-file", "-e", f"HEAD:{GUARD_SCRIPT}") is not None:
            return WARN, ("cannot read the default branch (refs/remotes/origin/HEAD); run there: "
                          "git remote set-head origin -a, then re-run doctor")
        return None
    script = _git_raw(repo, "show", f"{rev}:{GUARD_SCRIPT}")
    if script is None:
        # No guard as last fetched; a remote that moved since may have added one.
        if _remote_head_current(repo, rev) is False:
            return WARN, ("the remote default branch moved since the last fetch and may ship the "
                          "guard; run there: git fetch origin, then re-run doctor")
        return None
    # The git directory exactly as Git printed it, only its newline dropped: trimmed or decoded
    # as text, a name ending in a space or a CR would be another directory, or none.
    d = Path(os.fsdecode(common.removesuffix(b"\n")))
    again = f"run there: {GUARD_ACTIVATE}"
    # Activation's newline rule comes before its other core.hooksPath rules. The value is read
    # as activation reads it (bytes, one trailing newline dropped), so a CR is not a newline.
    if b"\n" in (_hooks_path_at(repo) or b""):
        return WARN, ("core.hooksPath contains a newline, which the guard cannot compare "
                      f"reliably; set a plain absolute path, then {again}")
    diverging = _worktree_divergence(repo, d)
    if diverging:
        return WARN, ("the worktrees with these git directories resolve core.hooksPath "
                      f"differently from here ({', '.join(map(_printable_path, diverging))}), "
                      "so Git there would not run the guard; write core.hooksPath identically in "
                      "every worktree (same absolute path, no trailing slash difference), or "
                      f"unset it everywhere, then {again}")

    # Where Git looks for the hook, and nothing a branch could replace on the way.
    hooks_set = _git_raw(repo, "config", "--get", "core.hooksPath") is not None
    hooks_path = (_git_raw(repo, "config", "--path", "core.hooksPath") or "").strip()
    if hooks_set:
        if not hooks_path:
            return WARN, ("core.hooksPath is set but empty, so Git runs no hooks; unset it "
                          f"(git config --unset core.hooksPath), then {again}")
        hp = Path(hooks_path)
        if not hp.is_absolute() or _crosses_work_tree(hp) or \
                _crosses_work_tree(hp / "pre-commit"):
            return WARN, (f"core.hooksPath ({_printable_path(hooks_path)}) is relative or passes "
                          f"through a work tree, where a branch could replace the hook; {again}")
        hook_file = hp / "pre-commit"
        hook = (_read_bytes(hook_file) or b"").decode(errors="replace")
        wired = _GUARD_REQ in hook.splitlines()
    else:
        hook_file = d / "hooks" / "pre-commit"
        wired = hook_file.is_file()
    # .git/hooks matters only while Git uses it (no core.hooksPath).
    watched = (*_GUARD_ARTIFACTS, *(() if hooks_set else ("hooks", "hooks/pre-commit")))
    links = [n for n in watched if (d / n).is_symlink()]
    if links:
        return WARN, f"{', '.join(links)} in {_printable_path(d)} is a symlink; {again}"
    if not (wired and os.access(hook_file, os.X_OK) and os.access(d / "secret-guard-run", os.X_OK)):
        return WARN, f"not active in this clone; {again}"

    # What the default branch's script writes, compared with what the clone has.
    on_path = shutil.which("pre-commit")
    if on_path is None:
        return WARN, ("cannot verify: pre-commit is not on PATH "
                      f"(pipx install pre-commit==4.7.0), then {again}")
    roots, git_dir = _repo_worktrees(repo), d.resolve()
    recorded = (_read_bytes(d / "secret-guard-pre-commit") or b"").decode(errors="replace").strip()
    for which, exe in (("on PATH", on_path), ("recorded", recorded)):
        if exe and _in_repo_worktrees(Path(exe), roots, git_dir):
            return WARN, (f"the pre-commit {which} ({_printable_path(exe)}) is in a checkout of "
                          "this repository, where a branch can replace it; put the pipx one first "
                          f"on PATH, then {again}")
    legacy = d / "hooks" / "pre-commit.legacy"
    if not hooks_set and (legacy.exists() or legacy.is_symlink()):
        approved = (_read_bytes(d / "secret-guard-legacy.approved") or b"").decode().strip()
        current = (_git_raw(repo, "hash-object", "--", str(legacy)) or "").strip()
        if legacy.is_symlink() or not current or approved != current:
            return WARN, ("hooks/pre-commit.legacy is not approved as it is now, so every commit "
                          f"stops before the guard; review it, then run there: {GUARD_ACTIVATE} "
                          "--approve-legacy (or delete it)")
        if not os.access(legacy, os.X_OK):
            return WARN, ("hooks/pre-commit.legacy is approved but not executable, so every commit "
                          "fails before the guard; chmod +x it (or delete it), then re-run doctor")
    dry = _dry_activation(repo, rev, script)
    if isinstance(dry, str):
        return WARN, f"cannot verify (a dry activation failed: {dry}); {again}"
    tmp, expected = dry
    try:
        names = [*_GUARD_ARTIFACTS] + ([] if hooks_set else ["hooks/pre-commit"])
        differ = [n for n in names if _read_bytes(d / n) != _read_bytes(expected / n)]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if differ:
        return WARN, (f"stale or modified ({', '.join(differ)} differ from what the default "
                      f"branch's script writes); {again}")
    current = _remote_head_current(repo, rev)
    if current is None:
        return WARN, ("matches the last fetched default branch, but the remote could not be "
                      "asked (git ls-remote origin HEAD) to confirm it is still current")
    if not current:
        return WARN, ("the remote default branch moved since the last fetch; run there: "
                      f"git fetch origin, then re-run doctor (and {GUARD_ACTIVATE} if it warns)")
    return OK, ""


def run(cfg: Config, *, strict: bool = False) -> int:
    r = _Report()

    print("== core ==")
    v = sys.version_info
    r.row(OK if v >= (3, 11) else MISSING, "python >= 3.11",
          f"{v[0]}.{v[1]}.{v[2]}", required=True)
    try:
        import ensurepip  # noqa: F401 — probe THIS interpreter, pre-venv (clean Ubuntu lacks it)
        r.row(OK, "python venv (ensurepip)")
    except ModuleNotFoundError:
        r.row(MISSING, "python venv (ensurepip)",
              "sudo apt-get install -y python3-venv", required=True)
    r.row(OK if _have("make") else MISSING, "make",
          "" if _have("make") else "install make (the front-door target runner)",
          required=True)
    if _have("git"):
        name = subprocess.run(["git", "config", "--get", "user.name"],
                              capture_output=True, text=True).stdout.strip()
        email = subprocess.run(["git", "config", "--get", "user.email"],
                               capture_output=True, text=True).stdout.strip()
        if name and email:
            r.row(OK, "git + identity")
        else:
            r.row(WARN, "git + identity",
                  "set git config user.name / user.email (sign-offs need them)")
    else:
        r.row(MISSING, "git", "install git", required=True)
    try:
        cfg.bundle_root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cfg.bundle_root):
            pass
        r.row(OK, f"bundle root writable ({cfg.bundle_root.name}/)")
    except OSError as exc:
        r.row(MISSING, "bundle root writable", str(exc), required=True)

    if _have("git"):
        from . import sweep  # lazy: doctor stays import-light
        seen: set[Path] = set()
        for repo in [cfg.root, *sweep.target_checkouts(cfg)]:
            repo = repo.resolve()
            if repo in seen or not repo.is_dir():
                continue
            seen.add(repo)
            status = secret_guard_status(repo)
            if status is not None:
                label = "secret guard" if repo == cfg.root.resolve() else f"secret guard ({repo.name})"
                r.row(status[0], label, status[1])

    print()
    print("== model leaves (from pdca.toml) ==")
    leaves = _command_leaves(cfg)
    if not leaves:
        r.row(OK, "all leaves are stubs", "no model CLI needed (offline mode)")
    seen: set[str] = set()
    for role, leaf in leaves.items():
        binary = leaf.argv[0]
        if binary in seen:
            continue
        seen.add(binary)
        label = f"{binary} ({role}, family={leaf.family or 'generic'})"
        if not _have(binary):
            r.row(MISSING, label, f"install '{binary}' — [leaves.{role}] runs it")
            continue
        auth = _auth_probe(leaf.family)  # not `probe` — that name is the row-cmd runner
        if auth:
            r.row(auth[0], label, auth[1])
        else:
            r.row(OK, label)

    vendor = _reviewer_vendor(cfg)
    if vendor is not None:
        r.row(vendor[0], "reviewer vendor", vendor[1], required=vendor[2])

    print()
    print("== contribution (gh) ==")
    if _have("gh"):
        if subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0:
            r.row(OK, "gh CLI + auth")
        else:
            r.row(UNAUTH, "gh CLI", "run 'gh auth login' (publish/merge/revert need it)")
    else:
        r.row(MISSING, "gh CLI",
              "https://github.com/cli/cli — publish/merge/revert need it")
    if cfg.notes_cmd:
        tool = cfg.notes_cmd.split()[0]
        found = _have(tool) or (cfg.root / tool).exists()  # PATH or a repo-relative script
        r.row(OK if found else WARN, f"notes_cmd tool ({tool})",
              "" if found else "the Plan beat's tracker fetch will fail without it")

    # Each Check leaf read ONCE, as its spawn reads it: the reading prints operator warnings,
    # and both the posture rows and the dependency rows below need it (#917).
    readings = _check_leaf_readings(cfg)
    postures = [(c.role, *_check_leaf_posture(cfg, c)) for c in readings]
    postures += [(role, *_plan_leaf_posture(cfg, leaf)) for role, leaf in _plan_review_leaves(cfg)]
    if postures:
        print()
        print("== reviewer sandbox posture ==")
        # A leaf sandbox weaker than the harness's own is visible BEFORE a run: REQUIRED unless
        # `posture_reason` records why, then a WARN that `--strict` still escalates (#917).
        for role, status, hint, required in postures:
            r.row(status, f"reviewer sandbox posture ({role})", hint, required=required)

    publisher = _publisher_posture(cfg)
    if publisher is not None:
        print()
        print("== publisher sandbox ==")
        r.row(publisher[0], "publisher sandbox", publisher[1], required=publisher[2])

    if _sandbox_expected(cfg, readings):
        print()
        print("== leaf sandbox ==")
        # The sandbox does not fail closed on its own: with `sandbox.enabled` true but a
        # dependency missing, Claude Code DISABLES the sandbox, warns, and runs every command
        # unconfined. A leaf would then run *everything* outside a sandbox that pdca.toml and
        # docs 05 both say bounds it to the named commands. So these are REQUIRED — the
        # consequence of a miss is not a degraded feature, it is a false security claim (#289).
        # Every seed now carries `failIfUnavailable`, so a miss makes the leaf refuse to start
        # instead: still REQUIRED, as a reviewer that cannot start reviews nothing.
        # Not on macOS (#1053): Claude Code's macOS sandbox uses neither bwrap nor socat, so
        # the rows there are two false REQUIRED failures. Every other platform keeps them, native
        # Windows included: no sandbox starts there at all, and dropping the rows would let
        # doctor pass while every claude leaf refuses to start.
        deps = {} if sys.platform == "darwin" else _SANDBOX_DEPS
        for tool, (why, package) in deps.items():
            r.row(OK if _have(tool) else MISSING, f"{tool} ({why})",
                  "" if _have(tool) else
                  f"sudo apt install {package} — without it the leaf sandbox cannot start, so "
                  "the leaf refuses to run",
                  required=True)
        # Present is not enough on an AppArmor host that restricts user namespaces: the
        # sandbox then cannot START (#950). Linux only (bwrap is Linux's); no bwrap ⇒ the
        # row above already says so, and there is nothing to probe. `_have` looks those rows'
        # tools up on the PATH a claude leaf gets (`_leaf_path`), so the `bwrap` row is OK
        # exactly when the leaf has a `bwrap`, the installer's copy included, and the probe
        # runs the one the leaf would run.
        if sys.platform.startswith("linux") and _have("bwrap"):
            status, hint = _nested_userns_probe()
            r.row(status, "nested user namespaces (bwrap)", hint, required=True)

    print()
    print("== workspace ==")
    # Footprint preflight (issue #297): quota exhaustion mid-`cargo test` produces an
    # arbitrary failing test name, so a gating red gets misattributed to the patch until a
    # human traces it. Surface it HERE, before a run — statvfs is O(1); never `du` a
    # multi-hundred-GB tree.
    if cfg.doctor_min_free_gb > 0:
        for where in _space_roots(cfg):
            label = ("free disk space" if where == cfg.root
                     else f"free disk space ({where.name})")
            try:
                fs_gb = shutil.disk_usage(where).free / (1024 ** 3)
                quota_gb = _quota_free_gb(where)
                # The EFFECTIVE headroom is the tighter of filesystem free and this
                # user's quota (#297 review round 12): the motivating incident was
                # EDQUOT on a shared volume that showed hundreds of fs-level GiB —
                # disk_usage alone cannot see per-user quotas.
                bound = quota_gb is not None and quota_gb < fs_gb
                eff = quota_gb if bound else fs_gb
                low = eff < cfg.doctor_min_free_gb
                what = "user-quota headroom" if bound else "free"
                caveat = ("" if quota_gb is not None or shutil.which("quota")
                          else " (fs-level; per-user quotas not visible — install "
                               "quota-tools to probe them)")
                r.row(WARN if low else OK, label,
                      f"{eff:.1f} GiB {what} < {cfg.doctor_min_free_gb:g} GiB "
                      "threshold — gate runs will false-red on quota; run "
                      "'pdca sweep' (or 'pdca sweep --remove')" if low
                      else f"{eff:.1f} GiB {what}{caveat}")
            except OSError as exc:
                r.row(WARN, label, f"could not stat {where}: {exc}")
    # A full temp filesystem fails pip, `mktemp` in a gate and a leaf's own files, each with an
    # error that reads like the patch's (#1261).
    for label, found in (("free temp space", _temp_space(cfg)),
                         ("TMPDIR granted to claude leaves", _temp_grant(cfg))):
        if found is not None:
            r.row(found[0], label, found[1])
    # Concurrent Check leaves' memory bounds add up (#1043): say so before a run, not as an
    # oomd kill mid-Check. No row at all while they run one at a time.
    budget = _check_leaf_budget(cfg, _host_ram())
    if budget is not None:
        r.row(budget[0], "Check leaf memory budget", budget[1])
    lanes_n, integs, ovfs = _footprint_counts(cfg)
    if ovfs:
        r.row(WARN, "harness worktree footprint",
              f"{ovfs} orphaned overflow tree(s) (crash leftovers) — run 'pdca sweep'")
    else:
        r.row(OK, "harness worktree footprint",
              f"{lanes_n} lane / {integs} integration worktree(s)")

    rows = _expand_checks(getattr(cfg, "doctor_checks", []), cfg.lanes)
    if rows:
        last_group = None
        for row in rows:
            group = row.get("group") or "project checks ([[doctor.checks]])"
            if group != last_group:
                print()
                print(f"== {group} ==")
                last_group = group
            rc = probe(row["cmd"], cfg)
            fail_status = row.get("level", MISSING)  # WARN for optional rows
            r.row(OK if rc == 0 else fail_status, row["id"],
                  "" if rc == 0 else row.get("hint", ""),
                  required=bool(row.get("required", False)))

    print()
    if r.required_failed:
        print("doctor: REQUIRED checks failed — fix the lines above first.")
        return 1
    if strict and r.non_ok:
        print("doctor (--strict): non-OK rows present.")
        return 1
    tail = " — some optional pieces need attention (see above)" if r.non_ok else ""
    print(f"doctor: required checks OK{tail}.")
    return 0
