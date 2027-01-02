"""Architecture measures over an Act review window (issue #1229).

A measure is a number the TARGET repository keeps in a committed JSON file, such as the
baseline of an import check or of an exit gate. ``[[act.measures]]`` names it, and this module
reads it at the commit where the review window starts and at the one where it ends, says
whether it got worse, and names the merges that moved it. It computes and records; what to do
about a worse measure is the human's decision in Act.

Three rules hold throughout:

* **The checkout is only read.** Values come out of git's object store
  (``git cat-file blob <commit>:<file>``), so no file, index or branch of the checkout moves and
  nothing of the target is run. The one write is the fetch of the target branch's
  remote-tracking ref.
* **What cannot be read is "not measured"**, with the reason: never zero, never unchanged.
* **A bundle is named on evidence only.** The commit that changed the file is found in the
  branch's first-parent history, its pull request by asking GitHub, the bundle by the pull
  request in its ``publish.json``. Where a link is missing, the record says which.

It loads nothing of the harness: ``act`` hands in the configuration.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date as _date, timedelta
from pathlib import Path

#: Windows already reviewed, oldest first, in ``process/``. The next review starts where the
#: last one ended.
RECORD = "act-architecture.json"
NOT_MEASURED = "not measured"
_GIT_TIMEOUT = 120   # seconds; the fetch is the only slow call
_GH_TIMEOUT = 30
# As worktree._NO_HOOKS: no hook and no fsmonitor command of the checkout runs. Paths are
# literal, and a replace ref never stands in for the commit that is named.
_GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=",
        "-c", "gc.auto=0", "-c", "maintenance.auto=false",
        "--no-replace-objects", "--literal-pathspecs")
_TARGET = re.compile(r"([\w.-]+(?:/[\w.-]+)+)\s*@\s*([^\s:^~?*\[\\+-][^\s:^~?*\[\\]*)")
_PR = re.compile(r"([^/\s]+/[^/\s]+)/pull/(\d+)(?:[/?#].*)?$")


@dataclass(frozen=True)
class Measure:
    """One ``[[act.measures]]`` row. ``problem`` says why it cannot be used, or is ""."""

    name: str
    target: str   # "org/repo@branch", or the text as configured when it is not that
    file: str
    key: tuple
    worse: str
    problem: str = ""


def parse(raw: object) -> Measure:
    """A configured row as a :class:`Measure`. A row that is wrong stays in the review as
    "not measured": a typo must not read as "nothing to report"."""
    row = raw if isinstance(raw, dict) else {}
    target, file, worse = (str(row.get(k, "")).strip() for k in ("target", "file", "worse"))
    key = row.get("key", [])
    key = key if isinstance(key, list) else [key]
    name = str(row.get("name", "")).strip() or " ".join([file, *map(str, key)]).strip()
    m = _TARGET.fullmatch(target)
    problem = ""
    if not m:
        problem = 'its `target` must be "org/repo@branch"'
    elif not file or file.startswith(("/", "./")) or ".." in file.split("/") or "\n" in file:
        problem = "its `file` must be a path from the top of the target repository"
    elif not all(isinstance(k, (str, int)) and not isinstance(k, bool) for k in key):
        problem = "its `key` must be a name, or a list of names and positions"
    elif worse not in ("higher", "lower"):
        problem = 'its `worse` must be "higher" or "lower"'
    return Measure(" ".join(name.split()) or "(unnamed measure)",
                   f"{m[1]}@{m[2]}" if m else target or "(no target)",
                   file, tuple(k if isinstance(k, (str, int)) else str(k) for k in key),
                   worse, problem)   # a TOML date in `key` must not break the JSON record


# ---------------------------------------------------------------------------- reading
def _git(repo: Path, *args: str) -> tuple[int, bytes]:
    try:
        r = subprocess.run([*_GIT, "-C", str(repo), *args], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=_GIT_TIMEOUT,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return -1, b""
    return r.returncode, r.stdout


def _commits(repo: Path, *args: str) -> list[str] | None:
    """The commit ids a ``git`` command prints, or None when it failed."""
    rc, out = _git(repo, *args)
    return out.decode("ascii", "replace").split() if rc == 0 else None


def _commit(repo: Path, rev: str) -> str:
    return "".join(_commits(repo, "rev-parse", "--verify", "--quiet", rev + "^{commit}") or [])


def value_at(repo: Path, commit: str, m: Measure) -> tuple[int | float | None, str]:
    """``(value, "")`` of ``m`` at ``commit``, or ``(None, why)``. A number is its own value; a
    list or a table counts its entries."""
    rc, blob = _git(repo, "cat-file", "blob", f"{commit}:{m.file}")
    if rc != 0:
        return None, f"{m.file} is not there or cannot be read"
    try:
        v = json.loads(blob.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, f"{m.file} is not JSON"
    for k in m.key:
        try:
            if not isinstance(v, list if isinstance(k, int) else dict):
                raise KeyError(k)
            v = v[k]
        except (KeyError, IndexError):
            return None, f"{m.file} has no {' / '.join(map(str, m.key))}"
    if isinstance(v, (list, dict)):
        return len(v), ""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not -1e300 < v < 1e300:
        return None, f"{' / '.join(map(str, m.key)) or m.file} is not a number"
    return v, ""


# ---------------------------------------------------------------------------- the window
def _start_at(repo: Path, end: str, commit: str) -> dict:
    """The window starts at ``commit``, where the last review ended."""
    if _commit(repo, commit) != commit or _git(
            repo, "merge-base", "--is-ancestor", commit, end)[0] != 0:
        return {"commit": None, "how": f"the last review ended at {commit[:12]}, which is not "
                                       "in the branch's history"}
    return {"commit": commit, "how": "where the last review ended"}


def _start_on(repo: Path, end: str, day: str, how: str) -> dict:
    """The window starts with the branch as it was when ``day`` began (UTC)."""
    try:   # git reads any text as some date, so only a real one is passed on
        if _date.fromisoformat(day).isoformat() != day:
            raise ValueError(day)
        eve = _date.fromisoformat(day) - timedelta(days=1)
    except (ValueError, OverflowError):
        return {"commit": None, "how": "no date to start from"}
    # `--before` includes its own second, so the last one before the day, not its first
    got = _commits(repo, "rev-list", "-1", "--first-parent", f"--before={eve}T23:59:59Z", end)
    if not got:
        return {"commit": None, "how": f"no commit on the branch before {day} ({how})"}
    return {"commit": got[0], "how": f"the branch before {day}, {how}"}


def _end(repo: Path, remote: str, branch: str) -> dict:
    """The target branch as it is now. A fetch that fails leaves the last fetched commit, and
    the record says so: the next window starts there, so nothing is skipped."""
    ref = f"refs/remotes/{remote}/{branch}"
    # `--refmap=`: no other mapping of the remote is applied; one may name a local branch
    fetched = _git(repo, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                   "--no-write-fetch-head", "--refmap=", remote,
                   f"+refs/heads/{branch}:{ref}")[0] == 0
    commit = _commit(repo, ref)
    if not commit:
        return {"commit": None, "how": f"{remote}/{branch} cannot be read"}
    return {"commit": commit, "how": f"{remote}/{branch}" + (
        "" if fetched else " as last fetched: the fetch failed, so it may be behind")}


def measure(rows: list, *, checkout: Callable[[str], Path], remote: str, bundle_root: Path,
            last_end: Callable[[str], str], day: Callable[[str], tuple[str, str]],
            scope: str) -> list[dict]:
    """One window per target the ``rows`` name, in their order. ``last_end(target)`` is the
    commit the last review ended at, or ""; ``day(target)`` the date to start from without one, and
    what that date is. Never raises for what it cannot read."""
    groups: dict[str, list[Measure]] = {}
    for m in map(parse, rows):
        groups.setdefault(m.target, []).append(m)
    out = []
    for target, measures in groups.items():
        start = end = {"commit": None, "how": "the target is not usable"}
        t = _TARGET.fullmatch(target)
        repo = checkout(t[1]) if t else None
        if repo is not None and not (repo / ".git").exists():
            start = end = {"commit": None, "how": f"no checkout of {t[1]}"}
        elif repo is not None:
            start = end = _end(repo, remote, t[2])
            if end["commit"]:
                last = last_end(target)
                start = (_start_at(repo, end["commit"], last) if last else
                         _start_on(repo, end["commit"], *day(target)))
        out.append({"target": target, "scope": scope, "start": start, "end": end,
                    "measures": [_judge(m, repo, start, end, bundle_root) for m in measures]})
    return out


def _judge(m: Measure, repo: Path | None, start: dict, end: dict, bundle_root: Path) -> dict:
    row: dict = {"name": m.name, "file": m.file, "key": list(m.key), "worse": m.worse}
    for side, at in (("start", start), ("end", end)):
        if m.problem:
            row[side], why = None, m.problem
        elif not at["commit"]:
            row[side], why = None, at["how"]
        else:
            row[side], why = value_at(repo, at["commit"], m)
        if why:
            row[f"{side}_why"] = why
    a, b = row["start"], row["end"]
    if a is None or b is None:
        row["verdict"] = NOT_MEASURED
    elif a == b:
        row["verdict"] = "unchanged"
    elif (b > a) == (m.worse == "higher"):
        row["verdict"] = "worse"
        row["moved_by"], row["unexplained"] = _movers(
            m, repo, start["commit"], end["commit"], b - a, bundle_root)
    else:
        row["verdict"] = "better"
    return row


# ---------------------------------------------------------------------------- who moved it
def _movers(m: Measure, repo: Path, start: str, end: str, change: int | float,
            bundle_root: Path) -> tuple[list[dict], str]:
    """The commits of the branch that made ``m`` worse, each with its pull request and bundles,
    and what they leave unexplained ("" when they, with the commits that made it better,
    account for the whole ``change``)."""
    log = _commits(repo, "rev-list", "--reverse", "--first-parent", f"{start}..{end}", "--",
                   m.file)
    if log is None:
        return [], "the history of the file cannot be read"
    movers, net, unread = [], 0, 0
    bundles = None
    for c in log:
        was, now = value_at(repo, f"{c}^1", m)[0], value_at(repo, c, m)[0]
        if was is None or now is None:
            unread += 1
            continue
        net += now - was
        if now == was or (now > was) != (m.worse == "higher"):
            continue
        bundles = _bundles_by_pr(bundle_root) if bundles is None else bundles
        pr, why = _pull_request(*m.target.split("@", 1), c)
        movers.append({"commit": c, "from": was, "to": now, "pr": pr, "why": why,
                       "bundles": bundles.get(_pr_id(pr), []) if pr else []})
    if unread:
        return movers, (f"{unread} commit(s) changed {m.file} where the value cannot be read "
                        "before or after")
    if not math.isclose(net, change, rel_tol=1e-9, abs_tol=1e-9):
        return movers, "the commits found do not add up to the change"
    return movers, ""


def _pull_request(repo: str, branch: str, commit: str) -> tuple[str, str]:
    """``(url, "")`` of the one merged pull request that put ``commit`` on the target branch,
    by GitHub's own record of it, or ``("", why)``. The commit message is not evidence."""
    try:
        r = subprocess.run(["gh", "api", f"repos/{repo}/commits/{commit}/pulls"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           timeout=_GH_TIMEOUT)
        prs = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        prs = None
    if not isinstance(prs, list):
        return "", "GitHub could not be asked for its pull request"
    merged = []
    for p in prs:
        base = p.get("base") if isinstance(p, dict) else None
        url = str(p.get("html_url", "")) if isinstance(base, dict) else ""
        if url and p.get("merged_at") and base.get("ref") == branch \
                and _pr_id(url)[0] == repo.lower():
            merged.append((url, p.get("merge_commit_sha") == commit))
    exact = [url for url, is_merge in merged if is_merge] or [url for url, _ in merged]
    if len(exact) != 1:
        return "", ("GitHub names no merged pull request for it" if not exact else
                    "GitHub names more than one merged pull request for it")
    return exact[0], ""


def _pr_id(url: str) -> tuple[str, str]:
    m = _PR.search(url)
    return (m[1].lower(), m[2]) if m else ("", "")


def _bundles_by_pr(bundle_root: Path) -> dict[tuple[str, str], list[str]]:
    """Every bundle's recorded pull request (``publish.json``), as pull request → bundles."""
    out: dict[tuple[str, str], list[str]] = {}
    for p in sorted(bundle_root.glob("issue_*/publish.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pr = _pr_id(str(rec.get("pr_url") or "")) if isinstance(rec, dict) else ("", "")
        if pr[1]:
            out.setdefault(pr, []).append(p.parent.name)
    return out


# ---------------------------------------------------------------------------- the record
def load(process_dir: Path) -> list[dict] | None:
    """The recorded windows, oldest first; ``[]`` without a record, None for one that cannot be
    read (which :func:`record` then leaves alone)."""
    try:
        data = json.loads((process_dir / RECORD).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    windows = data.get("windows") if isinstance(data, dict) else None
    ok = isinstance(windows, list) and all(isinstance(w, dict) for w in windows)
    return windows if ok else None


def last_end(process_dir: Path, target: str) -> str:
    """The commit the last recorded review of ``target`` ended at, or "". A ``--since`` review
    does not count: it may have left out what lies between the review before it and its date."""
    for w in reversed(load(process_dir) or []):
        end = w.get("end")
        commit = end.get("commit") if isinstance(end, dict) else None
        if w.get("target") == target and w.get("scope") != "since" \
                and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40,64}", commit):
            return commit
    return ""


def reviewed_before(process_dir: Path, target: str) -> str | None:
    """The date of the review before the first one that recorded ``target`` ("" when there was
    none), or None when no review has. It is what the window starts from while
    :func:`last_end` has nothing: every review so far was a ``--since`` one or could not read
    the branch, and Act's own date of the last review is then the date of one of those."""
    for w in load(process_dir) or []:
        if w.get("target") == target:
            return str(w.get("reviewed_before") or "")
    return None


def record(process_dir: Path, date: str, windows: list[dict]) -> str:
    """Add the windows of the review of ``date``. Returns why it could not, or "". The caller
    holds the Act session lock."""
    if not windows:
        return ""
    old = load(process_dir)
    if old is None:
        return f"{RECORD} cannot be read, so it is left as it is"
    path = process_dir / RECORD
    tmp = path.with_name(f"{RECORD}.tmp.{os.getpid()}")
    try:
        process_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"windows": [*old, *({"date": date, **w} for w in windows)]},
                                  indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        return f"{RECORD} cannot be written ({e.strerror})"
    return ""


# ---------------------------------------------------------------------------- what Act reads
def render(windows: list[dict]) -> list[str]:
    """The section of the Act index and log entry, as lines; ``[]`` without measures."""
    if not windows:
        return []
    out = ["## Architecture measures"]
    for w in windows:
        out.append(f"- {w['target']}: from {_at(w['start'])} to {_at(w['end'])}")
        out += [f"  - {_line(m)}" for m in w["measures"]]
    if findings(windows):
        out.append("- Each measure that got worse is a finding: decide on a process delta or a "
                   "design issue for it, or record why it stands.")
    return out


def findings(windows: list[dict]) -> list[str]:
    """One line for every measure that got worse, with what moved it."""
    return [f"{_line(m)} ({w['target']})"
            for w in windows for m in w["measures"] if m["verdict"] == "worse"]


def _at(side: dict) -> str:
    return f"{side['commit'][:12]} ({side['how']})" if side["commit"] else \
        f"{NOT_MEASURED} ({side['how']})"


def _line(m: dict) -> str:
    def side(name: str) -> str:
        return str(m[name]) if m[name] is not None else f"{NOT_MEASURED} ({m[f'{name}_why']})"

    line = f"{m['name']}: {side('start')} → {side('end')}"
    if m["verdict"] == NOT_MEASURED:
        return line + "; not compared"
    if m["verdict"] != "worse":
        return f"{line}, {m['verdict']}"
    line += f", ⚠ got worse ({m['worse']} is worse)"
    if m["moved_by"]:
        line += "; moved by " + "; ".join(map(_mover, m["moved_by"]))
    if m["unexplained"]:
        line += f"; not fully attributed: {m['unexplained']}"
    return line


def _mover(v: dict) -> str:
    change = v["to"] - v["from"]
    by = f"{change:+d}" if isinstance(change, int) else f"{change:+g}"
    at = f"commit {v['commit'][:12]}"
    if not v["pr"]:
        return f"{at} ({by}; no bundle named: {v['why']})"
    who = ", ".join(v["bundles"]) or "no bundle of this instance"
    return f"{who} ({by}; {v['pr']}, {at})"
