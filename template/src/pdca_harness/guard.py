"""Vendor-neutral STOP-discipline guard for the Do beat.

The claude builder gets the STOP discipline mechanically from a PreToolUse hook
(``.claude/hooks/builder_guard.py``): its ``gh`` calls are held to an allow-list —
reads, comments (with ``--body``, ``--body-file`` and ``--repo`` only) and a DRAFT PR
(``gh pr create --draft``) — so ``gh pr ready`` / ``merge`` / ``review --approve``,
which are the human's Check sign-off, and every other ``gh`` call off the list are
blocked. A builder of any OTHER family has no hook machinery, so it used to run with
nothing but cwd confinement between it and marking its own PR ready.

This module closes that gap without a second rule set: it writes a tiny ``gh``
shim into a private directory, prepends that directory to the leaf's ``PATH``,
and the shim asks THE SAME ``builder_guard.py`` (its ``--argv`` CLI mode, given the
arguments exactly as ``gh`` gets them, stdin from ``/dev/null``) for a verdict
before ``exec``-ing the real ``gh``. It runs ``gh`` only on the hook's allow answer
(:data:`_ALLOW`). Any other call exits 2 with the guard's explanation on stderr, one the
hook gives no answer for too (a hook too old to know ``--argv`` exits 0 and prints
nothing). The allow-list therefore stays single-sourced in the hook file.

``git`` is not judged: keeping a push off a protected branch is the host's job. The
shim misses a ``gh`` started past its ``PATH`` entry: by an absolute path to the real
``gh``, ``command -p gh``, ``env -i gh`` or ``PATH=… gh``. Like the hook, it judges no
environment variable (``GH_DEBUG``, ``GH_PAGER`` and others change what an allowed call
does, #1246), and it lets a comment reach a host that merges on a comment command and
``gh api`` GET read whatever the token can.

Best-effort by design: no real ``gh`` on PATH or no hook file ⇒ the env is
returned unchanged (there is nothing to guard / nothing to guard with). The
threat model is a confused model, not an adversary — same as the claude hook.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from .config import Config

# The answer `builder_guard.py --argv` prints when it allows a call; the hook's `_ALLOW` is the
# same line. The shim runs the real gh on this answer only.
_ALLOW = "pdca-guard: allow"

_SHIM = """\
#!/bin/sh
# pdca guard shim — STOP discipline for the Do beat. Single-sourced verdict:
# .claude/hooks/builder_guard.py --argv (the claude PreToolUse hook's allow-list: reads,
# comments, a draft PR), given the arguments exactly as gh gets them. gh runs only on the
# hook's allow answer. Not judged: git (protected branches are the host's job), a gh run
# past this PATH entry, environment variables such as GH_DEBUG or GH_PAGER; a comment reaches
# a host that merges on a comment command, and gh api GET reads whatever the token can.
verdict=$("{python}" "{guard}" --argv gh "$@" </dev/null)
[ "$?:$verdict" = "0:{allow}" ] && exec "{gh}" "$@"
echo "Blocked by the builder STOP discipline: gh did not run, {guard} did not allow it." >&2
exit 2
"""

# Every shim directory shim_env has put on a PATH in this process (issue #950). On a claude
# leaf's PATH, `leaves.sandbox_path` lets only these stay ahead of the leaf sandbox's bwrap
# copy. A directory that merely has a shim-like name is not the guard, so it gets no such place.
_SHIM_DIRS: set[str] = set()


def shim_dirs() -> frozenset[str]:
    """The shim directories :func:`shim_env` has made in this process (a snapshot)."""
    return frozenset(_SHIM_DIRS)


def shim_env(cfg: Config, env: dict | None) -> dict:
    """``env`` with a guarded ``gh`` first on ``PATH`` (see module docstring).

    Returns a copy; the input mapping is never mutated. The shim directory is a
    per-invocation tempdir (mode 0700 via mkdtemp) left to the OS tmp reaper."""
    out = dict(env or {})
    guard_py = cfg.root / ".claude" / "hooks" / "builder_guard.py"
    real_gh = shutil.which("gh")
    if not guard_py.is_file() or not real_gh:
        return out
    shim_dir = Path(tempfile.mkdtemp(prefix="pdca-guard-"))
    shim = shim_dir / "gh"
    shim.write_text(
        _SHIM.format(python=sys.executable, guard=guard_py, gh=real_gh, allow=_ALLOW),
        encoding="utf-8",
    )
    shim.chmod(0o755)
    base_path = out.get("PATH", os.environ.get("PATH", ""))
    out["PATH"] = f"{shim_dir}{os.pathsep}{base_path}" if base_path else str(shim_dir)
    _SHIM_DIRS.add(str(shim_dir))
    return out
