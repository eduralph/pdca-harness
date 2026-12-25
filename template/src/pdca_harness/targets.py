"""Where a bundle's contribution goes: the repository and base branch its brief names, and
that repository's checkout on this disk (issue #1076, #505 §1).

``publish`` resolves both for every step it takes, and so do the footprint sweep and the
doctor, which need nothing else from it. They live in a module of their own so that those
two can resolve a target without loading ``publish``, which imports ``leaves`` when it
loads. ``publish`` imports its own names back, so each ``publish.<name>`` that a caller reads,
or a test patches, still resolves. This module loads nothing of the harness but ``brief``
and ``config``.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import brief
from .config import Config


def _resolve_target(d: Path) -> tuple[str, str, str]:
    """``(repo_spec, base_branch, slug)`` from the brief, e.g.
    ``("example-org/example-repo", "main", "fix-the-thing")``.

    The target field is commonly written with markdown backticks and/or trailing prose
    after the branch; ``brief.repo_target`` isolates the ref on each side of ``@`` so that
    style doesn't corrupt the resolved checkout/base (see #25). That parse lives in
    ``brief`` — with the other per-field accessors — rather than here (issue #387): the
    same value has to reach a bundle-scoped gate command as ``$PDCA_BRIEF_BASE``, and a
    second implementation of it is exactly what #235 and #262 were."""
    bp = d / "brief.md"
    repo_spec, base = brief.repo_target(bp)
    slug = brief.field(bp, "slug") or d.name.removeprefix("issue_")
    return repo_spec, base, _slugify(slug)


def _slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.strip().lower()).strip("-")


def _checkout_path(cfg: Config, repo_spec: str) -> Path:
    """Local checkout for an upstream ``repo_spec``: :func:`_checkout_place`, resolved."""
    return _checkout_place(cfg, repo_spec).resolve()


def _checkout_place(cfg: Config, repo_spec: str) -> Path:
    """Where ``repo_spec``'s checkout is looked for, before any symlink on the way is
    followed. A configured ``[publisher.checkouts]`` entry wins (relative paths resolve
    against the project root); otherwise the sibling convention ``<root>/../<last-segment>``
    (e.g. 'org/foo' → ../foo)."""
    mapped = cfg.repo_checkouts.get(repo_spec)
    if mapped:
        p = Path(mapped)
        return p if p.is_absolute() else cfg.root / p
    return cfg.root.parent / repo_spec.split("/")[-1]
