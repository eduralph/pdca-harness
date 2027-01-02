"""Token usage per leaf attempt (#1207).

One JSON line per leaf attempt in ``<bundle>/usage.jsonl``, read from the event stream the
driver already drains. An iterate does not archive the file, so a bundle's total covers every
round. Each row: ``leaf``, ``round`` and ``attempt`` (from 1), ``family``, ``model``, ``ok``,
``measured``, the four counts (:data:`_FIELDS`) and ``at`` (UTC).

What was not measured is never a zero. An attempt whose stream reported no usage (killed, or a
family with no stream), and an interactive publisher or splitter session, has ``"measured":
false`` and null counts; a count the vendor leaves out is null too.

Recording is best effort: it never fails a leaf or changes a decision. Nothing in the driver
reads the file, and it decides no state. A leaf that can write the bundle could forge a row, so
the file is the driver's (``state.EVIDENCE_OWNERS``): what a builder, a sizer pass or a gate row
changes in it is undone or refused like any other of its files. The driver's own row is
written only once such a comparison is over (:meth:`Log.flush`).
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import stat
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

from . import unfinished

USAGE_LOG = "usage.jsonl"

_FIELDS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
# claude's ``result.modelUsage`` (per model, sub-agents included) and ``result.usage``.
_CLAUDE_MODEL = ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
                 "outputTokens")
_CLAUDE_MAIN = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
                "output_tokens")


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _sum(values: list[int | None]) -> int | None:
    """The sum of what was reported; None when nothing was."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


class Collector:
    """An ``on_event`` observer that keeps the usage one attempt's stream reports."""

    def __init__(self) -> None:
        self.counts: dict[str, int | None] | None = None
        self.models: list[str] = []

    def __call__(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "result":
            self._claude(ev)
        elif kind == "turn.completed":
            self._codex(ev)

    def _claude(self, ev: dict) -> None:
        # The session's totals so far, so the newest ``result`` replaces an earlier one.
        # Never summed from the ``assistant`` events: their output counts are partial.
        per_model = ev.get("modelUsage")
        if isinstance(per_model, dict) and per_model:
            rows = [u for u in per_model.values() if isinstance(u, dict)]
            names, keys = sorted(per_model), _CLAUDE_MODEL
        elif isinstance(ev.get("usage"), dict):
            rows, names, keys = [ev["usage"]], [], _CLAUDE_MAIN
        else:
            return
        counts = {f: _sum([_count(u.get(k)) for u in rows]) for f, k in zip(_FIELDS, keys)}
        if any(counts.values()):       # all zero: an API error's report, which measured nothing
            self.counts, self.models = counts, names

    def _codex(self, ev: dict) -> None:
        u = ev.get("usage")
        if not isinstance(u, dict):
            return
        total, cached = _count(u.get("input_tokens")), _count(u.get("cached_input_tokens"))
        # codex counts the cached input in ``input_tokens``, so without that count the rest is
        # unknown too. It reports no cache writes.
        turn = {"input_tokens": None if None in (total, cached) else max(total - cached, 0),
                "cache_read_tokens": cached,
                "cache_write_tokens": None,
                "output_tokens": _count(u.get("output_tokens"))}
        if any(turn.values()):
            seen = self.counts or dict.fromkeys(_FIELDS)
            self.counts = {f: _sum([seen[f], turn[f]]) for f in _FIELDS}


class Log:
    """The rows one leaf run owes its bundle.

    ``deferred`` holds them in memory until :meth:`flush`, for a leaf around which the driver
    compares the bundle: a row written before that comparison would read as the leaf's doing.
    """

    def __init__(self, bundle: Path, leaf: str, *, deferred: bool = False) -> None:
        self.bundle, self.leaf, self.deferred = bundle, leaf, deferred
        self.attempt = 1
        self._rows: list[dict] = []

    def add(self, collector: Collector, *, family: str, model: str, ok: bool) -> None:
        """One attempt's row. ``model`` is the one the driver asked for, for a stream that names
        none. Raises no ``Exception``."""
        with contextlib.suppress(Exception):
            self._rows.append({
                "leaf": self.leaf,
                "round": len(list(self.bundle.glob("iteration-v*"))) + 1,
                "attempt": self.attempt,
                "family": family,
                "model": ",".join(collector.models) or model or None,
                "ok": ok,
                "measured": collector.counts is not None,
                **(collector.counts or dict.fromkeys(_FIELDS)),
                "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            })
            if not self.deferred:
                self.flush()

    def flush(self, window: unfinished.Window | None = None) -> None:
        """Append the rows held so far. Raises no ``Exception``: rows that cannot be written are
        dropped, with a line on stderr.

        They are dropped too where the record of an unfinished beat holds the bundle
        (:mod:`unfinished`), or ``window``, the one around this leaf, is still open (an
        interrupt cut its comparison short): the row would be one more change to that record,
        which then held the bundle until it was deleted. A leftover that holds nothing stays,
        with this file left out of it."""
        rows, self._rows = self._rows, []
        if not rows:
            return
        try:
            if window is not None and window.recorded():
                raise OSError("what the leaf left in the bundle was not judged")
            if unfinished.settle(self.bundle, only=(USAGE_LOG,)):
                raise OSError("a beat's record beside the bundle stands in the way")
            _append(self.bundle / USAGE_LOG, "".join(json.dumps(r) + "\n" for r in rows))
        except Exception as exc:  # noqa: BLE001 — best effort: never a leaf's failure
            with contextlib.suppress(Exception):
                print(f"usage: {self.bundle.name} — the token usage of {len(rows)} {self.leaf} "
                      f"attempt(s) was not recorded ({exc})", file=sys.stderr)


def _append(path: Path, text: str) -> None:
    """Append ``text`` to the regular file at ``path``, in one write (Check leaves can run
    together). A leaf can have left something else there: a link, or a second name of another
    file, must not steer the driver's write, and a FIFO must not block it."""
    if path.is_symlink():              # for a host without O_NOFOLLOW
        raise OSError(f"{path.name} is a symbolic link")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0), 0o666)
    with open(fd, "ab", buffering=0) as fh:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise OSError(f"{path.name} is not a regular file of its own")
        raw = text.encode("utf-8")
        if fh.write(raw) != len(raw):  # a full disk, say
            fh.write(b"\n")            # so that the next row has a line of its own
            raise OSError(f"only part of it could be written to {path.name}")


class _Attempt:
    """One attempt under way: ``observe`` is its ``on_event``; ``ok`` once it succeeded."""

    def __init__(self, observe: Callable[[dict], None] | None) -> None:
        self.observe, self.ok = observe, False


@contextlib.contextmanager
def attempt(log: Log | None, *, family: str, model: str,
            on_event: Callable[[dict], None] | None) -> Iterator[_Attempt]:
    """Around one spawn of a leaf: its row goes to ``log`` however it ends, an interrupt
    included, with what its stream had reported by then (:meth:`Log.add`). ``on_event`` still
    sees every event. No ``log``: nothing is observed or recorded."""
    if log is None:
        yield _Attempt(on_event)
        return
    collector = Collector()

    def observe(ev: dict) -> None:
        with contextlib.suppress(Exception):
            collector(ev)
        if on_event is not None:
            on_event(ev)

    now = _Attempt(observe)
    try:
        yield now
    finally:
        log.add(collector, family=family, model=model, ok=now.ok)
