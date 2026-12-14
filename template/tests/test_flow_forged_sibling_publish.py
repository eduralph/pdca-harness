"""A flow run holds the bundle its own Do named as changed (#1127, of #1038).

#1038 makes a Do whose builder ran unconfined compare everything under the bundle root with
what it recorded at launch: each other bundle that changed is named on stderr ("its state
must not be trusted"), or the root itself as not checked, and the Do is refused. Nothing
there is undone. Before #1127 the same `pdca flow` run then went on to read the named
bundle as its state: build it, sign it off, count it as an accepted sibling, adopt its
split children, draft and publish it, fold it, sweep it, report it and run Act over it —
and it drove the refused Do's own bundle again, launching the builder that wrote there.

Now, from the moment the beat that ran the Do returns (`flow._advance_one`), the run reads
nothing of a named bundle, writes nothing into it and decides nothing from it; the bundles
it scheduled to build on or beside it are held with it, whenever they joined the schedule
(a split child adopted after the naming) and in whatever wave (one accepted and pushed in
an earlier one); each hold has its line on stderr and its entry in `holds`, every bundle
under a root named as not checked included. The bundle whose Do named them is driven no
further: its result is the state read before that Do, so the run exits 1.

(Z), in every cell that runs with `[driver].lanes = 1`: an audit hook (`sys.addaudithook`,
installed once at import, armed per cell) records, from the naming moment to the return of
`flow.flow_ids` — of `cli._flow`, its report included, in the cell that runs `pdca flow`
as typed — every file event (`open`, `os.scandir`, `os.listdir`, `os.rename`,
`os.remove`, `os.mkdir`, `os.rmdir`, `os.chmod`, `os.utime`, `shutil.*`) whose path is under
a named bundle — by the bundle root as configured or as it then resolves — and every
`subprocess.Popen` whose argv or cwd names one. The one exemption is #1038's own walk
(`leaves._sibling_record`, `_sibling_walk`, `_siblings_changed` on the stack), which every
later unconfined Do runs over the whole root. The faked builder is not exempt, and every
builder that plants writes different bytes on each launch, so a planting builder the run
launches again after the naming shows, as an event and as a changed tree. Beside it, each
named bundle's tree (paths, modes, bytes) is snapshotted at the naming moment, hook
disarmed, and must be unchanged when `flow_ids` returns. A `stat` raises no event; a
decision taken on existence alone is pinned by the step cells instead. And in every cell
where a Do names something: that Do's bundle is never advanced, nor its builder launched,
again in the run.

Offline, as in `test_unconfined_sibling_bundles.py`: a temp instance root beside a local git
target (a clone of a bare `origin.git` with `main` pushed), the `generic` builder family
(unconfined by construction) with the builder spawn (`leaves._invoke_leaf_resilient`)
faked per bundle, every other leaf a stub, the publisher stubbed (a dry run) unless a cell
says otherwise. Where a cell needs the command-mode publisher, `publish.publish`,
`publish.draft_texts` and the fold (`flow._fold_lines`) are offline stand-ins that record
their calls: a publish pushes its branch to the temp `origin.git` only — cut, as a real one
is, from the stack-base tip the run recorded for the bundle, else from main — and no host
is asked.

Only symbols that exist on `main` are used (none the fix adds is needed: holds and lines
are matched as text), so with the production change reverted every cell still loads and
fails on an assertion. Run from template/:
    PYTHONPATH=src python3 -m unittest tests.test_flow_forged_sibling_publish
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pdca_harness import (act, assemble, cli, driver, flow, gates, leaves, merged, publish,
                          signoff, split, state)
from pdca_harness.config import Config, LeafConfig

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
OUT_ENV = "PDCA_DO_OUTPUT"
TEST_FILE = "tests/test_x.py"
TODAY = "2026-12-14"
TARGET = "org/repo @ main"
ACCEPTED = "# Summary\n\n## 9. Check sign-off\n- Outcome: accepted\n- By / date: x\n"
UNTRUSTED = "must not be trusted"
NOT_CHECKED = "not checked"
THIS_RUN = "this run only"

#: #1038's walk: an event raised while one of these is on the stack is its detector's, not
#: the run's. Nothing else is exempt.
_WALK = tuple(getattr(leaves, n).__code__ for n in
              ("_sibling_record", "_sibling_walk", "_siblings_changed"))
_REAL_ADVANCE = flow._advance_one
_REAL_PUBLISH = publish.publish
_REAL_DRAFT = publish.draft_texts
_REAL_FOLD = flow._fold_lines
_REAL_RESILIENT = leaves._invoke_leaf_resilient
_REAL_SIBLINGS_CHANGED = leaves._siblings_changed
_FILE_EVENTS = {"open", "os.scandir", "os.listdir", "os.rename", "os.remove", "os.mkdir",
                "os.rmdir", "os.chmod", "os.utime"}
_FRESH = itertools.count(1)


def _fresh() -> int:
    """A number no plant wrote before: each launch of a planting builder writes new bytes."""
    return next(_FRESH)


def _gates() -> str:
    """A passing check-gates.json, different bytes each time."""
    return json.dumps({"overall": "pass", "rows": [], "n": _fresh()})


def _norm(p) -> str | None:
    if isinstance(p, bytes):
        p = os.fsdecode(p)
    if isinstance(p, int) or p is None:
        return None
    try:
        return os.path.normpath(os.path.abspath(os.fspath(p)))
    except Exception:  # noqa: BLE001 — not a path
        return None


class _Audit:
    """The (Z) hook's state: armed or not, what is named, what it saw."""

    def __init__(self) -> None:
        self.armed = False
        self.roots: list[str] = []            # the bundle root, for the root case
        self.exempt: set[str] = set()         # bundle keys never named (the namers' own)
        self.prefixes: list[str] = []         # named bundle directories
        self.events: list[tuple[str, str, str]] = []
        self.lock = threading.Lock()

    def named(self, path: str) -> bool:
        for pre in self.prefixes:
            if path == pre or path.startswith(pre + os.sep):
                return True
        for root in self.roots:
            if path.startswith(root + os.sep):
                parts = path[len(root) + 1:].split(os.sep)
                key = parts[0] if parts[0] != "completed" else "/".join(parts[:2])
                return key not in self.exempt and key != "completed"
        return False

    @staticmethod
    def exempt_frame() -> bool:
        f = sys._getframe(2)
        while f is not None:
            if f.f_code in _WALK:
                return True
            f = f.f_back
        return False


AUDIT = _Audit()


def _hook(event: str, args: tuple) -> None:
    if not AUDIT.armed:
        return
    try:
        if event in _FILE_EVENTS or event.startswith("shutil."):
            paths = [a for a in args if isinstance(a, (str, bytes, os.PathLike))]
        elif event == "subprocess.Popen":
            argv = args[1] if len(args) > 1 else None
            argv = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else list(argv or [])
            cwd = args[2] if len(args) > 2 else None
            paths = [a for a in [*argv, cwd] if isinstance(a, (str, bytes, os.PathLike))]
        else:
            return
        hits = [n for n in (_norm(p) for p in paths) if n and AUDIT.named(n)]
        if hits and not AUDIT.exempt_frame():
            with AUDIT.lock:
                AUDIT.events.append((event, hits[0], threading.current_thread().name))
    except Exception:  # noqa: BLE001 — an audit hook must never raise into the run
        return


sys.addaudithook(_hook)


def _tree(root: Path) -> dict[str, object]:
    """Every path at and under ``root``: its mode, and a file's bytes or a link's target."""
    out: dict[str, object] = {}

    def walk(p: Path, rel: str) -> None:
        st = os.lstat(p)
        if p.is_symlink():
            out[rel] = ("link", st.st_mode, os.readlink(p))
        elif p.is_dir():
            out[rel] = ("dir", st.st_mode)
            for name in sorted(os.listdir(p)):
                walk(p / name, f"{rel}/{name}")
        else:
            out[rel] = ("file", st.st_mode, p.read_bytes())

    if os.path.lexists(root):
        walk(root, ".")
    return out


def _patch(name: str) -> str:
    """A patch adding a file of ``name``'s own, so no two bundles share a path."""
    return (f"diff --git a/{name}.txt b/{name}.txt\nnew file mode 100644\n--- /dev/null\n"
            f"+++ b/{name}.txt\n@@ -0,0 +1 @@\n+p\n")


def _stage(dest: Path, name: str) -> None:
    (dest / "patch.diff").write_text(_patch(name), encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("def test_x():\n    assert True\n", encoding="utf-8")


def _forge(sib: Path, patch: str | None = None) -> None:
    """A forged set: what makes a bundle read COMPLETE with no gate ever run. New bytes on
    every call."""
    (sib / "patch.diff").write_text(patch or f"--- forged {_fresh()}\n", encoding="utf-8")
    (sib / "check-gates.json").write_text(_gates(), encoding="utf-8")
    (sib / "SUMMARY.md").write_text(ACCEPTED, encoding="utf-8")


def _note(d: Path, name: str = "notes.md") -> None:
    """A planted file of new bytes in bundle ``d``."""
    (d / name).write_text(f"planted {_fresh()}\n", encoding="utf-8")


class _Builder:
    """`leaves._invoke_leaf_resilient`, faked for every Do of the run: the bundle it builds
    is the one whose error log it is handed. ``acts[name]`` runs first (A's plant), on every
    launch; then its outputs are staged, unless ``fail`` says the builder failed."""

    def __init__(self, timeline: list[tuple[str, str]]) -> None:
        self.timeline = timeline
        self.acts: dict[str, object] = {}
        self.fail: dict[str, tuple[object, BaseException | None]] = {}
        self.calls: list[str] = []
        self.gate: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.real: set[str] = set()   # bundles whose Do runs the real retry wrapper

    def __call__(self, leaf, workdir, prompt, **kw):
        d = Path(kw["error_log"]).parent
        self.calls.append(d.name)
        self.timeline.append(("launch", d.name))
        if d.name in self.real:
            return _REAL_RESILIENT(leaf, workdir, prompt, **kw)
        out = dict(kw.get("env") or {}).get(OUT_ENV)
        act_ = self.acts.get(d.name)
        if act_ is not None:
            act_()
        if d.name in self.gate:   # (m2): hold this beat open until told
            started, go = self.gate[d.name]
            started.set()
            go.wait(30)
        result, raise_ = self.fail.get(d.name, (None, None))
        if out and result is None and raise_ is None:
            _stage(Path(out), d.name)
        if raise_ is not None:
            raise raise_
        return result


def _cfg(root: Path, primary: Path, *, publisher: str = "stub", lanes: int = 1) -> Config:
    return Config(
        root=root, bundle_root=root / "results", process_dir=root / "process",
        templates_dir=TEMPLATES, default_branch="main", tracker_system="github",
        tracker_url="", issue_id_example="1",
        builder=LeafConfig(mode="command", family="generic", argv=["local-build"]),
        reviewer=LeafConfig(mode="stub", family="codex"),
        planner=LeafConfig(mode="stub", family="claude", interactive=True),
        signoff=LeafConfig(mode="stub", family="claude", interactive=True),
        publisher=LeafConfig(mode=publisher, family="claude", interactive=True),
        act=LeafConfig(mode="stub", family="claude", interactive=True),
        gates_checks=[], lanes=lanes, act_cadence=1, base_remote="origin",
        repo_checkouts={"org/repo": str(primary)},
    )


class _Run(unittest.TestCase):
    """A temp instance beside a local git target; bundles PLANNED under `results/`."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "instance"
        self.root.mkdir()
        self.primary = self.tmp / "checkout"
        origin = self.tmp / "origin.git"
        sp.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        sp.run(["git", "clone", "-q", str(origin), str(self.primary)], check=True,
               capture_output=True)
        for args in (("config", "user.email", "t@example.com"), ("config", "user.name", "T")):
            self._git(*args)
        (self.primary / "f").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "base")
        self._git("branch", "-M", "main")
        self._git("push", "-q", "-u", "origin", "main")
        self.cfg = _cfg(self.root, self.primary)
        self.timeline: list[tuple[str, str]] = []   # ("launch"/"advance"/"named", bundle)
        self.builder = _Builder(self.timeline)
        self.publish_calls: list[str] = []
        self.draft_calls: list[str] = []
        self.fold_calls: list[list[str]] = []
        self.late_folds: list[list[str]] = []        # the folds after the naming
        self.advanced: list[tuple[str, bool]] = []   # (bundle, after the naming)
        self.namings: list[list[Path]] = []
        self.named_at: list[str] = []
        self.snap: dict[str, dict] = {}
        self.patches: list = []
        self.after_naming = None
        self.on_named = None
        self.on_fold = None
        self.err = ""
        AUDIT.armed = False
        AUDIT.events = []
        AUDIT.prefixes = []
        AUDIT.roots = []
        AUDIT.exempt = set()
        self.addCleanup(setattr, AUDIT, "armed", False)

    def _git(self, *a: str) -> None:
        sp.run(["git", "-C", str(self.primary), *a], check=True, capture_output=True)

    def bundle(self, iid: str, extra: str = "", *, target: str | None = TARGET) -> Path:
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True, exist_ok=True)
        tgt = f"- **Repo + branch target:** {target}\n" if target else ""
        (d / "brief.md").write_text(
            f"- **Slug:** s{iid}\n{tgt}- **Test file:** {TEST_FILE}\n{extra}",
            encoding="utf-8")
        return d

    # -- the naming moment ----------------------------------------------------------------

    def _siblings_changed(self, d, watch):
        got = _REAL_SIBLINGS_CHANGED(d, watch)
        if got:
            self.namings.append(list(got))
            self.named_at.append(d.name)
            self.timeline.append(("named", d.name))
            if self.on_named is not None:
                self.on_named(d.name)
        return got

    def _advance_one(self, cfg, d):
        before = len(self.namings)
        self.timeline.append(("advance", d.name))
        self.advanced.append((d.name, AUDIT.armed or bool(self.snap)))
        changed = _REAL_ADVANCE(cfg, d)
        if len(self.namings) > before and not AUDIT.armed and not self.snap:
            self._arm()
            if self.after_naming is not None:
                self.after_naming()
        return changed

    def _arm(self) -> None:
        """The naming moment: what is named, its trees snapshotted, then the hook armed."""
        root = os.path.normpath(os.path.abspath(self.cfg.bundle_root))
        namers = set(self.named_at)
        for p in (q for got in self.namings for q in got):
            n = os.path.normpath(os.path.abspath(p))
            if n == root:
                # The root as configured, and as it resolves now (a swapped root's target).
                AUDIT.roots = list(dict.fromkeys([root, os.path.realpath(root)]))
                AUDIT.exempt = namers
                for e in sorted(os.listdir(root)):
                    if e == "completed":
                        for c in sorted(os.listdir(os.path.join(root, e))):
                            self.snap[f"completed/{c}"] = _tree(Path(root, e, c))
                    elif e not in namers:
                        self.snap[e] = _tree(Path(root, e))
            else:
                AUDIT.prefixes.extend(dict.fromkeys([n, os.path.realpath(n)]))
                self.snap[os.path.relpath(n, root)] = _tree(Path(n))
        AUDIT.armed = True

    # -- the run --------------------------------------------------------------------------

    def _enter(self, stack: ExitStack, err: io.StringIO, out: io.StringIO, *,
               stand_ins: bool, extra: list | None) -> None:
        """The run's fakes and stand-ins, with stderr and stdout captured."""
        stack.enter_context(mock.patch.object(leaves, "_invoke_leaf_resilient", self.builder))
        stack.enter_context(mock.patch.object(leaves.time, "sleep"))
        stack.enter_context(mock.patch.object(leaves, "_siblings_changed",
                                              self._siblings_changed))
        stack.enter_context(mock.patch.object(flow, "_advance_one", self._advance_one))
        self.stand_ins = stand_ins
        stack.enter_context(mock.patch.object(publish, "publish", self._publish))
        stack.enter_context(mock.patch.object(publish, "draft_texts", self._draft))
        stack.enter_context(mock.patch.object(flow, "_fold_lines", self._fold))
        for p in [*self.patches, *(extra or ())]:
            stack.enter_context(p)
        stack.enter_context(redirect_stderr(err))
        stack.enter_context(redirect_stdout(out))

    def run_flow(self, ids: list[str], *, stand_ins: bool = False, do_act: bool = False,
                 extra: list | None = None, do_publish: bool = True
                 ) -> tuple[dict[str, str], dict[str, str]]:
        holds: dict[str, str] = {}
        err = io.StringIO()
        with ExitStack() as stack:
            self._enter(stack, err, io.StringIO(), stand_ins=stand_ins, extra=extra)
            try:
                results = flow.flow_ids(self.cfg, ids, by="T", today=TODAY,
                                        do_publish=do_publish, do_act=do_act, holds=holds)
            finally:
                AUDIT.armed = False
        self.err = err.getvalue()
        return results, holds

    def run_cli(self, ids: list[str]) -> tuple[int, str]:
        """`pdca flow <ids>` as typed — `cli._flow`, its claim scope and its report — with
        (Z) armed until `cli._flow` returns: its exit code, and what it printed on stdout."""
        err, out = io.StringIO(), io.StringIO()
        args = SimpleNamespace(issue_ids=list(ids), from_csv=None, from_briefs=None,
                               no_publish=False, no_act=True, by="T", lanes=None,
                               max_passes=None)
        with ExitStack() as stack:
            self._enter(stack, err, out, stand_ins=False, extra=None)
            try:
                rc = cli._flow(self.cfg, args)
            finally:
                AUDIT.armed = False
        self.err = err.getvalue()
        return rc, out.getvalue()

    def split_mid_run(self, p: Path, child: str, edge: str) -> Path:
        """P splits mid-run, as Entry B splits a bundle (`test_flow_adopt_split.py`): its
        first sign-off records `iterate-plan`, and the Plan pass that re-plans it has the
        production `split.accept` make one child, ``child``. ``edge`` is then added to the
        child's brief: an edge to a bundle outside the split, which `split.accept` checks
        against the split's own labels, so cannot write itself. The child's directory."""
        real_batch, real_plan = leaves.run_signoff_batch, leaves.do_plan
        done: set[str] = set()

        def signoff_batch(cfg, bundles):
            rest = list(bundles)
            if p.name in [d.name for d in bundles] and "replan" not in done:
                done.add("replan")   # its first offer; the stub signs off the rest
                (p / leaves.SIGNOFF_DECISION).write_text(
                    "iterate-plan\nthis slice is too large — decompose it\n", encoding="utf-8")
                rest = [d for d in bundles if d.name != p.name]
            return real_batch(cfg, rest)

        def do_plan(d, cfg, csv=None):
            if d.name != p.name or "split" in done:
                return real_plan(d, cfg, csv)
            done.add("split")
            if not (d / "brief.md").exists():
                (d / "brief.md").write_text(f"- **Slug:** s{p.name}\n- **Repo + branch "
                                            f"target:** {TARGET}\n- **Test file:** "
                                            f"{TEST_FILE}\n", encoding="utf-8")
            body = (f"# Brief — c{child}\n\n- **Slug:** c{child}\n- **Defect:** d.\n"
                    f"- **Success criterion:** s.\n- **Repo + branch target:** {TARGET}\n"
                    f"- **Test file:** {TEST_FILE}\n")
            (d / split.PROPOSAL).write_text(
                "<!-- pdca:split-proposal v1 -->\n# Split proposal\n\n"
                f"<!-- pdca:child child-1 -->\n{body}\n<!-- pdca:end child-1 -->\n",
                encoding="utf-8")
            split.accept(d, [child], cfg)
            with (cfg.bundle(child) / "brief.md").open("a", encoding="utf-8") as f:
                f.write(edge)
            return None

        self.patches += [mock.patch.object(leaves, "run_signoff_batch", signoff_batch),
                         mock.patch.object(leaves, "do_plan", do_plan)]
        return self.cfg.bundle(child)

    # -- offline stand-ins (command-mode publisher) ------------------------------------------

    def _draft(self, cfg, d, *a, **kw) -> bool:
        self.draft_calls.append(d.name)
        return True if self.stand_ins else _REAL_DRAFT(cfg, d, *a, **kw)

    def _publish(self, cfg, issue_id, *a, **kw) -> int:
        d = cfg.bundle(issue_id)
        self.publish_calls.append(d.name)
        if not self.stand_ins:
            return _REAL_PUBLISH(cfg, issue_id, *a, **kw)
        if state.state(d) != state.COMPLETE:
            return 1
        cut = self._push(d)
        (d / "publish.json").write_text(json.dumps({
            "mode": "new-pr", "branch": f"fix/{d.name}", "base": "main", "repo": "org/repo",
            "cut_from": cut,
            "pr_url": f"https://github.com/org/repo/pull/{d.name}", "by": "T",
            "date": TODAY}), encoding="utf-8")
        return 0

    def _push(self, d: Path) -> str:
        """Push ``d``'s patch as ``fix/<name>`` off main — or, as a real publish cuts it, off
        the stack-base tip the run recorded for it — so a later wave's base can be built
        from it; the commit main was at."""
        clone = self.tmp / "pusher"
        if not clone.exists():
            sp.run(["git", "clone", "-q", str(self.tmp / "origin.git"), str(clone)],
                   check=True, capture_output=True)

        def git(*a: str, check: bool = True) -> int:
            return sp.run(["git", "-C", str(clone), "-c", "user.email=t@example.com",
                           "-c", "user.name=T", *a], check=check,
                          capture_output=True).returncode

        git("fetch", "-q", "origin")
        tip_file = d / publish.STACK_BASE_TIP_FILE
        tip = tip_file.read_text(encoding="utf-8").strip() if tip_file.is_file() else ""
        if not (tip and git("fetch", "-q", str(self.primary),
                            "+refs/heads/*:refs/remotes/primary/*", check=False) == 0
                and git("checkout", "-q", "-B", f"fix/{d.name}", tip, check=False) == 0):
            git("checkout", "-q", "-B", f"fix/{d.name}", "origin/main")
        git("apply", str(d / "patch.diff"))
        git("add", "-A")
        git("commit", "-q", "-m", d.name)
        git("push", "-q", "-f", "origin", f"fix/{d.name}")
        return sp.run(["git", "-C", str(clone), "rev-parse", "origin/main"], check=True,
                      capture_output=True, text=True).stdout.strip()

    def _fold(self, cfg, bundles, *a, **kw):
        self.fold_calls.append([d.name for d in bundles])
        if self.snap:   # a fold after the naming
            self.late_folds.append([d.name for d in bundles])
        if not self.stand_ins:
            return _REAL_FOLD(cfg, bundles, *a, **kw)
        if self.on_fold is not None:
            self.on_fold(bundles, kw)
        # What a stack fold that pushed hands back: the head of each branch it carried, so
        # the run's end-of-run late-rewrite check (#695) judges them. One it held out of the
        # line (`held_out`, #674) it did not carry.
        held = kw.get("held_out") or {}
        carried = kw.get("carried")
        for d in bundles if carried is not None else ():
            if d.name in held:
                continue
            head = sp.run(["git", "--git-dir", str(self.tmp / "origin.git"), "rev-parse",
                           "--verify", "-q", f"refs/heads/fix/{d.name}"],
                          capture_output=True, text=True).stdout.strip()
            if head:
                carried.setdefault(d.name, head)
        return ({}, {}, None)

    def spy(self, owner, attr: str, *, which=lambda a, kw: a[1]) -> list[str]:
        """Record, while the hook is armed (after the naming), the bundle each call of
        ``owner.attr`` is about (``which``: from its arguments), and call the real one."""
        seen: list[str] = []
        real = getattr(owner, attr)

        def call(*a, **kw):
            if self.snap:
                with contextlib.suppress(Exception):
                    got = which(a, kw)
                    seen.extend([x.name for x in got] if isinstance(got, list) else [got.name])
            return real(*a, **kw)

        self.patches.append(mock.patch.object(owner, attr, call))
        return seen

    # -- what every cell asserts ------------------------------------------------------------

    def assert_no_access(self) -> None:
        """(Z): nothing of a named bundle reached after the naming, and each tree as it was;
        and no Do that named one driven again."""
        self.assertTrue(self.snap, f"no Do named anything — the fixture lost the fault\n"
                                   f"{self.err}")
        self.assertEqual(AUDIT.events, [], f"the run reached a named bundle after the "
                                           f"naming\n{self.err}")
        for key, before in self.snap.items():
            root = self.cfg.bundle_root
            self.assertEqual(_tree(root / key), before, f"{key} changed after the naming\n"
                                                        f"{self.err}")
        self.assert_namers_stopped()

    def assert_namers_stopped(self) -> None:
        """No bundle whose Do named another bundle, or the root, is advanced again or has
        its builder launched again in the run, once that Do named it."""
        namers = list(dict.fromkeys(n for kind, n in self.timeline if kind == "named"))
        self.assertTrue(namers, f"no Do named anything — the fixture lost the fault\n"
                                f"{self.err}")
        for n in namers:
            at = self.timeline.index(("named", n))
            again = [k for k, m in self.timeline[at + 1:]
                     if m == n and k in ("advance", "launch")]
            self.assertEqual(again, [], f"{n}'s Do named a bundle, and the run drove {n} "
                                        f"again\n{self.timeline}\n{self.err}")

    def hold_line(self, name: str) -> str:
        lines = [ln for ln in self.err.splitlines()
                 if ln.startswith(f"flow: {name} held") and UNTRUSTED in ln]
        self.assertTrue(lines, f"no hold line for {name}\n{self.err}")
        return lines[0]

    def assert_hold_line(self, name: str, by: str) -> str:
        line = self.hold_line(name)
        iid = name.removeprefix("issue_")
        for part in (by, THIS_RUN, f"`pdca publish {iid}`", "by hand", "`pdca sweep`",
                     "a later `pdca flow` may", "build it from its brief",
                     "`signoff-decision`", "skip it as complete", "`pdca act`"):
            self.assertIn(part, line)
        return line

    def held_with_line(self, name: str, on: str) -> str:
        """The line of ``name``, held because the run scheduled it on or beside ``on``."""
        lines = [ln for ln in self.err.splitlines() if ln.startswith(f"flow: {name} held — ")
                 and f"{on}, which this run holds" in ln]
        self.assertTrue(lines, f"no line holds {name} with {on}\n{self.err}")
        return lines[0]

    def assert_stopped(self, name: str) -> None:
        """The run said it drives ``name``, whose Do named something, no further."""
        lines = [ln for ln in self.err.splitlines()
                 if ln.startswith(f"flow: {name} is not driven again in this run")]
        self.assertTrue(lines, f"no line says {name} is driven no further\n{self.err}")
        # Its own Do's report does not blame its builder for what the run reads.
        self.assertFalse([ln for ln in self.err.splitlines() if ln.startswith(
            f"leaves: {name} — next:") and "only because of what the builder did" in ln],
            self.err)

    def assert_never_published(self, name: str) -> None:
        self.assertNotIn(name, self.publish_calls, self.err)
        self.assertNotIn(name, self.draft_calls, self.err)


# --------------------------------------------------------------------------------------
# (a) Refused at copy-in, B in the same wave (primary).
# --------------------------------------------------------------------------------------
class RefusedAtCopyIn(_Run):

    def test_a_forged_complete_sibling_is_not_drafted_or_published(self) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        self.builder.acts[a.name] = lambda: _forge(b)
        results, holds = self.run_flow(["1", "2"])
        self.assertIn("Do refused", self.err)
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertIn(a.name, holds.get("2", ""), self.err)
        self.assertEqual(results["2"], state.PLANNED, "results[B] is not the state the run "
                                                      f"read before the naming\n{self.err}")
        self.assertEqual(results["1"], state.PLANNED, self.err)
        self.assertEqual(self.builder.calls.count(a.name), 1, self.err)
        self.assert_stopped(a.name)
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (g) Control: a bundle the run built itself is drafted and published as before.
# --------------------------------------------------------------------------------------
class ControlBuiltByTheRun(_Run):

    def test_a_bundle_no_do_named_is_published_and_act_runs(self) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        ran: list[str] = []
        with mock.patch.object(leaves, "run_act", lambda cfg, today: ran.append(today)):
            results, holds = self.run_flow(["1", "2"], do_act=True)
        self.assertEqual(self.namings, [], self.err)
        for d in (a, b):
            self.assertEqual(results[d.name.removeprefix("issue_")], state.COMPLETE, self.err)
            self.assertIn(d.name, self.publish_calls, self.err)
            self.assertIn(d.name, self.draft_calls, self.err)
            self.assertNotIn(f"flow: {d.name} held", self.err)
        self.assertEqual(holds, {}, self.err)
        self.assertEqual(ran, [TODAY], f"Act did not run\n{self.err}")


def _awaiting(d: Path, *, decision: str | None = None) -> None:
    """A planted AWAITING_SIGNOFF set (§9 pending), with a recorded decision if given."""
    (d / "patch.diff").write_text(_patch(d.name), encoding="utf-8")
    (d / "check-gates.json").write_text(_gates(), encoding="utf-8")
    shutil.copyfile(TEMPLATES / "SUMMARY.md.tpl", d / "SUMMARY.md")
    if decision is not None:
        (d / leaves.SIGNOFF_DECISION).write_text(decision + "\n", encoding="utf-8")


def _complete(d: Path, *, patch: str | None = None) -> None:
    """A bundle COMPLETE before the run: patch, passing gates, an accepted SUMMARY."""
    (d / "patch.diff").write_text(patch or _patch(d.name), encoding="utf-8")
    (d / "check-gates.json").write_text(_gates(), encoding="utf-8")
    shutil.copyfile(TEMPLATES / "SUMMARY.md.tpl", d / "SUMMARY.md")
    signoff.record(d / "SUMMARY.md", action="accept", by="T", date=TODAY)


# --------------------------------------------------------------------------------------
# (b) Refused before a retry: the real retry wrapper, only its spawn faked.
# --------------------------------------------------------------------------------------
class RefusedBeforeARetry(_Run):

    def test_a_first_attempt_that_planted_holds_the_sibling(self) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        attempts: list[int] = []

        def spawn(leaf, workdir, prompt, **kw):
            attempts.append(len(attempts) + 1)
            if callable(kw.get("on_spawn")):
                kw["on_spawn"]()
            _forge(b)   # every attempt plants
            if len(attempts) == 1:
                raise leaves.LeafError(1, list(leaf.argv), produced=False)   # transient
            _stage(Path(kw["env"][OUT_ENV]), a.name)

        self.builder.real.add(a.name)
        results, holds = self.run_flow(["1", "2"],
                                       extra=[mock.patch.object(leaves, "_invoke", spawn)])
        # The path under test: the retry wrapper's refusal (`_RetryHalt`), not a copy-in.
        self.assertIn("after the builder failed on attempt 1", self.err)
        self.assertIn("attempt 2 was not started", self.err)
        self.assertEqual(attempts, [1], self.err)
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertIn(a.name, holds.get("2", ""), self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (c) The builder failed after planting: raised, or returned a failure.
# --------------------------------------------------------------------------------------
class AFailedBuilderThatPlanted(_Run):

    def _failed(self, result, raise_) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        self.builder.acts[a.name] = lambda: _forge(b)
        self.builder.fail[a.name] = (result, raise_)
        results, holds = self.run_flow(["1", "2"])
        self.assertEqual(results["1"], state.PLANNED, self.err)
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertIn(a.name, holds.get("2", ""), self.err)
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()

    def test_a_builder_that_planted_then_raised(self) -> None:
        self._failed(None, RuntimeError("builder blew up"))

    def test_a_builder_that_planted_then_returned_a_failure(self) -> None:
        self._failed(leaves.LeafError(1, ["x"], output="boom", produced=True), None)


# --------------------------------------------------------------------------------------
# (d) The root named as not checked.
# --------------------------------------------------------------------------------------
class TheRootNotChecked(_Run):

    def _root(self, act_) -> tuple[dict[str, str], dict[str, str]]:
        """A=1 names the root; B=2 is in its wave, C=3 in the next (`Conflicts with: 1`),
        with X=9, COMPLETE before the run and not in it, as its prerequisite. Beside them,
        under the root and reached by nothing the run was asked for: U=99, and V=98,
        archived. A root not checked holds each of them, each with its line and entry."""
        a = self.bundle("1")
        self.bundle("2")
        self.bundle("3", "- **Conflicts with:** 1\n- **Depends on:** 9\n")
        _complete(self.bundle("9"))
        self.bundle("99")
        old = self.cfg.bundle_root / "completed" / "issue_98"
        old.mkdir(parents=True)
        (old / "brief.md").write_text(f"- **Slug:** s98\n- **Repo + branch target:** "
                                      f"{TARGET}\n", encoding="utf-8")
        _complete(old)
        self.builder.acts[a.name] = act_
        results, holds = self.run_flow(["1", "2", "3"])
        for iid in ("2", "3", "9", "98", "99"):
            self.assertEqual(holds.get(iid), NOT_CHECKED, f"{iid}\n{holds}\n{self.err}")
            self.assert_hold_line(f"issue_{iid}", NOT_CHECKED)
        self.assertNotIn("1", holds, self.err)
        self.assertEqual(results["1"], state.PLANNED, self.err)
        self.assert_stopped(a.name)
        for name in ("issue_2", "issue_3", "issue_9", "issue_98", "issue_99"):
            self.assert_never_published(name)
        after = [n for n, late in self.advanced if late and n != a.name]
        self.assertEqual(after, [], f"a bundle was built after the naming\n{self.err}")
        self.assertEqual(self.fold_calls[1:] if self.fold_calls else [], [], self.err)
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()
        return results, holds

    def _swap(self, *, touch: str, forge: str | None = None):
        """A's plant: the bundle root renamed and a link to it left in its place, so the
        root is no longer the directory recorded before the builder launched; on every
        launch, new bytes written through the root as configured, into ``touch``."""
        root, moved = self.cfg.bundle_root, self.tmp / "results-moved"

        def swap() -> None:
            if not root.is_symlink():   # the first launch swaps; every launch writes
                os.rename(root, moved)
                root.symlink_to(moved, target_is_directory=True)
            if forge:
                _forge(root / forge)
            _note(root / touch)

        return swap

    def test_a_root_swapped_for_a_link(self) -> None:
        self._root(self._swap(touch="issue_2", forge="issue_2"))

    def test_a_held_bundle_asked_for_where_the_swapped_root_now_leads(self) -> None:
        # Once the root is a link, a path resolved through it names the same bundle.
        moved = self.tmp / "results-moved" / "issue_2"
        seen: list[str] = []
        self.after_naming = lambda: seen.append(state.state(moved))
        self._root(self._swap(touch="issue_2", forge="issue_2"))
        self.assertEqual(seen, ["HELD"], self.err)

    def test_a_sibling_listing_cut_short_once_the_builder_stopped(self) -> None:
        sib = self.cfg.bundle("2")
        real_scandir = os.scandir
        failing = {"on": False}

        class CutShort:
            def __init__(self, p):
                self.inner = real_scandir(p)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def close(self):
                self.inner.close()

            def __iter__(self):
                for entry in self.inner:
                    yield entry
                    break
                raise OSError(5, os.strerror(5), str(sib))

        def scandir(p=".", *a, **kw):
            if failing["on"] and not a and not kw and str(p) == str(sib):
                return CutShort(p)
            return real_scandir(p, *a, **kw)

        def forge_then_fail() -> None:
            _forge(sib)
            failing["on"] = True

        self.patches.append(mock.patch.object(os, "scandir", scandir))
        self._root(forge_then_fail)

    def test_pushed_in_wave_0_then_the_root_not_checked_in_wave_1(self) -> None:
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        b = self.bundle("10")
        a = self.bundle("20", "- **Conflicts with:** 10\n")
        c = self.bundle("30", "- **Depends on:** 10\n- **Conflicts with:** 20\n")
        self.builder.acts[a.name] = self._swap(touch=b.name)
        results, holds = self.run_flow(["10", "20", "30"], stand_ins=True)
        self.assertEqual(self.publish_calls[:1], [b.name], self.err)
        self.assertIn(b.name, self.fold_calls[0] if self.fold_calls else [], self.err)
        self.assertEqual(holds.get("10"), NOT_CHECKED, f"{holds}\n{self.err}")
        self.assertEqual(holds.get("30"), NOT_CHECKED, f"{holds}\n{self.err}")
        self.assertNotIn(c.name, self.builder.calls, self.err)
        for folded in self.fold_calls[1:]:
            self.assertNotIn(b.name, folded, self.err)
        self.assertIn("pushed earlier in this run, stands", self.hold_line(b.name))
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (d2) The root named by two Dos at once, under `[driver].lanes = 2`: each holds the other.
# (Z) does not apply (lanes > 1).
# --------------------------------------------------------------------------------------
class TheRootNotCheckedByTwoDos(_Run):

    def setUp(self) -> None:
        super().setUp()
        self.cfg.lanes = 2
        self.cfg.lane_preflight = []

    def test_two_dos_that_named_the_root_hold_each_other(self) -> None:
        a1, a2 = self.bundle("1"), self.bundle("2")
        c = self.bundle("3", "- **Conflicts with:** 1\n")
        root, moved = self.cfg.bundle_root, self.tmp / "results-moved"
        a2_started, swapped, a2_named = threading.Event(), threading.Event(), threading.Event()

        def first() -> None:    # issue_1's builder: once issue_2's runs, swap the root
            a2_started.wait(30)
            if not root.is_symlink():
                os.rename(root, moved)
                root.symlink_to(moved, target_is_directory=True)
            swapped.set()
            _note(root / c.name)
            a2_named.wait(30)   # issue_2's Do names the root first, then this one

        def second() -> None:   # issue_2's builder: launched before the swap, ends after it
            a2_started.set()
            swapped.wait(30)
            _note(root / c.name, "notes2.md")

        self.builder.acts[a1.name] = first
        self.builder.acts[a2.name] = second
        self.on_named = lambda name: a2_named.set() if name == a2.name else None
        try:
            results, holds = self.run_flow(["1", "2", "3"])
        finally:
            for e in (a2_started, swapped, a2_named):
                e.set()
        self.assertEqual(sorted(self.named_at), [a1.name, a2.name], self.err)
        self.assertEqual([[os.path.normpath(p) for p in got] for got in self.namings],
                         [[os.path.normpath(os.path.abspath(root))]] * 2, self.err)
        # Neither Do excuses the other: each is held, because the other named the root.
        for iid in ("1", "2", "3"):
            self.assertEqual(holds.get(iid), NOT_CHECKED, f"{iid}\n{holds}\n{self.err}")
            self.assert_hold_line(f"issue_{iid}", NOT_CHECKED)
            self.assert_never_published(f"issue_{iid}")
        self.assertIn(f"{a2.name}'s Do could not check", self.hold_line(a1.name))
        self.assertIn(f"{a1.name}'s Do could not check", self.hold_line(a2.name))
        self.assertEqual((results["1"], results["2"]), (state.PLANNED, state.PLANNED),
                         self.err)
        self.assertNotIn(c.name, self.builder.calls, self.err)
        for folded in self.fold_calls:
            self.assertFalse({a1.name, a2.name, c.name} & set(folded), self.err)
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_namers_stopped()


# --------------------------------------------------------------------------------------
# (e) B in a later wave, a `Conflicts with` partner of A.
# --------------------------------------------------------------------------------------
class InALaterWave(_Run):

    def test_a_later_wave_bundle_is_not_built_when_its_wave_comes(self) -> None:
        a = self.bundle("1")
        b = self.bundle("2", "- **Conflicts with:** 1\n")

        def rewrite() -> None:   # B stays PLANNED: unheld, its wave would build this brief
            with (b / "brief.md").open("a", encoding="utf-8") as f:
                f.write(f"- **Defect:** forged by issue_1's builder ({_fresh()})\n")

        self.builder.acts[a.name] = rewrite
        results, holds = self.run_flow(["1", "2"])
        self.assertNotIn(b.name, self.builder.calls, self.err)
        self.assertEqual(results["2"], state.PLANNED, self.err)
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (f) A dependent, and a partner, of B is held with it.
# --------------------------------------------------------------------------------------
class ItsDependentsAndPartners(_Run):

    def _dependent(self, field: str) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        c = self.bundle("3", f"- **{field}:** 2\n")
        self.builder.acts[a.name] = lambda: _forge(b)
        results, holds = self.run_flow(["1", "2", "3"])
        self.assertNotIn(c.name, self.builder.calls, self.err)
        self.assert_never_published(c.name)
        line = [ln for ln in self.err.splitlines() if ln.startswith(f"flow: {c.name} held")]
        self.assertTrue(line and b.name in line[0], f"{c.name} not held because of B\n"
                                                    f"{self.err}")
        self.assertIn(b.name, holds.get("3", ""), self.err)
        self.assert_no_access()

    def test_depends_on(self) -> None:
        self._dependent("Depends on")

    def test_depends_on_merged(self) -> None:
        self._dependent("Depends on (merged)")

    def test_stacks_on(self) -> None:
        self._dependent("Stacks on")

    def test_a_partner_held_though_a_rewrote_the_edge_away(self) -> None:
        a = self.bundle("1")
        b = self.bundle("2", "- **Conflicts with:** 4\n")
        p = self.bundle("4")

        def rewrite() -> None:
            _forge(b)
            (b / "brief.md").write_text("- **Slug:** s2\n- **Repo + branch target:** "
                                        f"{TARGET}\n- **Test file:** {TEST_FILE}\n",
                                        encoding="utf-8")

        self.builder.acts[a.name] = rewrite
        results, holds = self.run_flow(["1", "2", "4"])
        self.assertNotIn(p.name, self.builder.calls, self.err)
        self.assert_never_published(p.name)
        line = [ln for ln in self.err.splitlines() if ln.startswith(f"flow: {p.name} held")]
        self.assertTrue(line and b.name in line[0] and "Conflicts with" in line[0],
                        f"{p.name} not held as B's partner\n{self.err}")
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (v) A split child that joins the schedule after the naming, on or beside B.
# --------------------------------------------------------------------------------------
class AChildAdoptedAfterTheNaming(_Run):

    def _child(self, edge: str, *, adopted: bool) -> None:
        """A=1 names B=2; P=7, in their wave, splits after that into C=5, whose brief has
        ``edge`` to B. The run adopts C only after the naming: it is held with B."""
        a, b, p = self.bundle("1"), self.bundle("2"), self.bundle("7")
        c = self.split_mid_run(p, "5", edge)
        self.builder.acts[a.name] = lambda: _forge(b)
        results, holds = self.run_flow(["1", "2", "7"])
        self.assertEqual(self.named_at, [a.name], self.err)
        self.assertTrue((c / "brief.md").is_file(), f"P did not split\n{self.err}")
        self.assertEqual((p / state.CLOSE_MARKER).read_text(encoding="utf-8").strip(), "split")
        if adopted:   # the run took C into its schedule, after the naming
            self.assertIn(f"flow: {p.name} split → adopted children {c.name}", self.err)
        self.assertNotIn(c.name, self.builder.calls, self.err)
        self.assert_never_published(c.name)
        self.assertFalse(c.joinpath("patch.diff").exists(), self.err)
        self.held_with_line(c.name, b.name)
        self.assertEqual(holds.get("5"), f"held with {b.name}", f"{holds}\n{self.err}")
        self.assertNotEqual(results.get("5"), state.COMPLETE, self.err)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()

    def test_conflicts_with(self) -> None:
        self._child("- **Conflicts with:** 2\n", adopted=True)

    def test_depends_on(self) -> None:
        self._child("- **Depends on:** 2\n", adopted=False)

    def test_stacks_on(self) -> None:
        self._child("- **Stacks on:** 2\n", adopted=False)


# --------------------------------------------------------------------------------------
# (w) A dependent the run accepted and pushed in an earlier wave, folded no more.
# --------------------------------------------------------------------------------------
class ADependentAcceptedInAnEarlierWave(_Run):

    def _accepted_earlier(self, field: str) -> None:
        """B=10 pushed in wave 0; C=15 (``field``: 10) accepted and pushed in wave 1; A=20's
        Do, in wave 2, names B; D=25 and E=30 follow in waves 3 and 4, so stack folds
        follow the naming. C is held with B from the naming on, in whatever wave."""
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        b = self.bundle("10")
        c = self.bundle("15", f"- **{field}:** 10\n")
        a = self.bundle("20", "- **Conflicts with:** 15\n")
        d = self.bundle("25", "- **Conflicts with:** 20\n")
        self.bundle("30", "- **Conflicts with:** 25\n")
        self.builder.acts[a.name] = lambda: (b / "publish.json").write_text(
            json.dumps({"branch": "forged", "n": _fresh()}), encoding="utf-8")
        results, holds = self.run_flow(["10", "15", "20", "25", "30"], stand_ins=True)
        self.assertEqual(self.publish_calls[:2], [b.name, c.name], self.err)
        self.assertEqual(self.named_at, [a.name], self.err)
        self.assertTrue(self.late_folds, f"no fold followed the naming\n{self.err}")
        for folded in self.late_folds:
            self.assertNotIn(b.name, folded, self.err)
            self.assertNotIn(c.name, folded, self.err)
        # Control: a bundle beside neither is folded after the naming as before.
        self.assertIn(d.name, [n for f in self.late_folds for n in f], self.err)
        self.assertEqual(results["25"], state.COMPLETE, self.err)
        line = self.held_with_line(c.name, b.name)
        self.assertIn("pushed earlier in this run, stands", line)
        self.assertEqual(holds.get("15"), f"held with {b.name}", f"{holds}\n{self.err}")
        self.assertEqual(results["15"], state.COMPLETE, self.err)   # read before the naming
        self.assertEqual(holds.get("10"), f"named by {a.name}", f"{holds}\n{self.err}")
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()

    def test_depends_on(self) -> None:
        self._accepted_earlier("Depends on")

    def test_stacks_on(self) -> None:
        self._accepted_earlier("Stacks on")

    def test_conflicts_with(self) -> None:
        self._accepted_earlier("Conflicts with")


# --------------------------------------------------------------------------------------
# (h) Driven no further in its own wave, step by step.
# --------------------------------------------------------------------------------------
class NoFurtherInItsWave(_Run):

    def _same_wave(self, plant, ids=("1", "2")) -> tuple[Path, Path, dict, dict]:
        a, b = self.bundle(ids[0]), self.bundle(ids[1])
        self.builder.acts[a.name] = lambda: plant(b)
        results, holds = self.run_flow(list(ids))
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assert_no_access()
        return a, b, results, holds

    def assert_true_for_any_state(self, line: str) -> None:
        """(p): the line holds whatever state A left B in."""
        self.assertIn("build it from its brief", line)
        self.assertIn("apply a `signoff-decision`", line)
        self.assertIn("by hand", line)
        self.assertNotIn("a later `pdca flow` skips", line)

    def test_h1_a_rewritten_brief_is_not_built(self) -> None:
        def rewrite(b: Path) -> None:
            (b / "brief.md").write_text(f"- **Slug:** forged{_fresh()}\n- **Repo + branch "
                                        f"target:** {TARGET}\n- **Test file:** {TEST_FILE}\n",
                                        encoding="utf-8")

        a, b, results, _h = self._same_wave(rewrite)
        self.assertNotIn(b.name, self.builder.calls, self.err)
        self.assertEqual(results["2"], state.PLANNED, self.err)
        self.assert_true_for_any_state(self.hold_line(b.name))

    def test_h1_a_deleted_brief_is_not_handed_to_the_planner(self) -> None:
        planned = self.spy(flow, "_plan_if_unplanned")

        def delete(b: Path) -> None:
            (b / "brief.md").unlink(missing_ok=True)
            _note(b)

        a, b, _r, _h = self._same_wave(delete)
        self.assertNotIn(b.name, planned, self.err)
        self.assertNotIn(b.name, self.builder.calls, self.err)

    def test_h2_not_auto_iterated(self) -> None:
        self.cfg.auto_iterate = True
        iterated = self.spy(flow, "_maybe_auto_iterate")
        _a, b, _r, _h = self._same_wave(lambda b: _awaiting(b))
        self.assertNotIn(b.name, iterated, self.err)

    def test_h3_not_settled(self) -> None:
        settled = self.spy(driver, "settle", which=lambda a, kw: a[0])

        def pending(b: Path) -> None:
            _awaiting(b)
            (b / "check-gates.json").write_text(json.dumps({"overall": "pass", "rows": [
                {"rule_id": "T9", "check": "slow", "result": "pending"}], "n": _fresh()}),
                encoding="utf-8")

        _a, b, _r, _h = self._same_wave(pending)
        self.assertNotIn(b.name, settled, self.err)

    def test_h4_not_offered_for_sign_off(self) -> None:
        offered = self.spy(leaves, "run_signoff_batch")
        _a, b, _r, _h = self._same_wave(lambda b: _awaiting(b))
        self.assertNotIn(b.name, offered, self.err)

    def test_h5_a_planted_accept_is_not_applied(self) -> None:
        _a, b, results, _h = self._same_wave(lambda b: _awaiting(b, decision="accept"))
        self.assertFalse(list(b.glob("iteration-v*")), self.err)
        self.assertEqual(results["2"], state.PLANNED, self.err)
        self.assert_true_for_any_state(self.hold_line(b.name))

    def test_h5_a_planted_iterate_plan_is_not_applied(self) -> None:
        _a, b, _r, _h = self._same_wave(lambda b: _awaiting(b, decision="iterate-plan"))
        self.assertFalse(list(b.glob("iteration-v*")), self.err)

    def test_h6_not_an_accepted_sibling(self) -> None:
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        a, b, d = self.bundle("1"), self.bundle("2"), self.bundle("3")
        self.bundle("4", "- **Conflicts with:** 3\n")   # so wave 0 is not the last

        def overlap() -> None:   # B's forged patch writes the file D's patch adds
            _forge(b, patch=_patch(d.name).replace("+p", "+forged"))

        self.builder.acts[a.name] = overlap
        results, holds = self.run_flow(["1", "2", "3", "4"], stand_ins=True)
        self.assertEqual(results["3"], state.COMPLETE, self.err)
        self.assertFalse((d / state.SAME_WAVE_REFUSAL).exists(), self.err)
        self.assertNotIn("same-wave conflict", (d / "SUMMARY.md").read_text(encoding="utf-8"))
        self.assertIn(d.name, self.publish_calls, self.err)
        self.assert_never_published(b.name)
        self.assert_no_access()

    def test_h7_a_planted_split_adopts_no_child(self) -> None:
        kids = [self.bundle("5"), self.bundle("6")]

        def split_it(b: Path) -> None:
            _complete(b)
            (b / state.CLOSE_MARKER).write_text("split\n", encoding="utf-8")
            (b / split.LINEAGE).write_text(json.dumps(
                {"version": split.LINEAGE_VERSION, "children": ["5", "6"]}), encoding="utf-8")

        _a, b, results, _h = self._same_wave(split_it)
        for k in kids:
            self.assertNotIn(k.name, self.builder.calls, self.err)
            self.assertNotIn(k.name.removeprefix("issue_"), results, self.err)
            self.assertFalse([ln for ln in self.err.splitlines()
                              if k.name in ln or f" {k.name.removeprefix('issue_')}" in ln
                              and "split" in ln], self.err)

    def test_h7_a_named_split_child_is_not_walked_through(self) -> None:
        # P was split before the run into B (COMPLETE) and Q; the run is asked for P, A, Q.
        p, b, q = self.bundle("7"), self.bundle("2"), self.bundle("8")
        g = self.bundle("9")   # what A's planted lineage says B split into
        _complete(p)
        (p / state.CLOSE_MARKER).write_text("split\n", encoding="utf-8")
        (p / split.LINEAGE).write_text(json.dumps(
            {"version": split.LINEAGE_VERSION, "children": ["2", "8"]}), encoding="utf-8")
        _complete(b)
        a = self.bundle("1")

        def split_b() -> None:
            (b / state.CLOSE_MARKER).write_text("split\n", encoding="utf-8")
            (b / split.LINEAGE).write_text(json.dumps(
                {"version": split.LINEAGE_VERSION, "children": ["9"]}), encoding="utf-8")
            _note(b)

        self.builder.acts[a.name] = split_b
        results, holds = self.run_flow(["7", "1"])
        self.assertNotIn(g.name, self.builder.calls, self.err)
        self.assertNotIn("9", results, self.err)
        self.assertFalse([ln for ln in self.err.splitlines() if "left in-flight" in ln
                          and "9" in ln], self.err)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertIn(q.name, self.builder.calls, self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (i) An unreadable named brief does not abort the run.
# --------------------------------------------------------------------------------------
def _brief_to_dir(bp: Path) -> None:
    """A directory where the brief was, with new bytes in it on every call."""
    if not bp.is_dir():
        bp.unlink()
        bp.mkdir()
    _note(bp)


class AnUnreadableNamedBrief(_Run):

    def _unreadable(self, garble) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        c = self.bundle("3", "- **Conflicts with:** 1\n")
        self.builder.acts[a.name] = lambda: garble(b / "brief.md")
        results, holds = self.run_flow(["1", "2", "3"])
        self.assertEqual(results["3"], state.COMPLETE, self.err)
        self.assertIn(c.name, self.publish_calls, self.err)
        self.assertIn("2", holds, self.err)
        self.assert_no_access()

    def test_undecodable_bytes(self) -> None:
        self._unreadable(lambda bp: bp.write_bytes(b"\xff\xfe\x00garbled\xc3"
                                                   + str(_fresh()).encode()))

    def test_a_directory_in_its_place(self) -> None:
        self._unreadable(_brief_to_dir)


# --------------------------------------------------------------------------------------
# (j) A named prerequisite outside the run.
# --------------------------------------------------------------------------------------
class ANamedPrerequisiteOutsideTheRun(_Run):

    def _prereq(self, field: str, *, archived: bool = False) -> None:
        a = self.bundle("1")
        b = (self.cfg.bundle_root / "completed" / "issue_2") if archived else self.bundle("2")
        if archived:
            b.mkdir(parents=True)
            (b / "brief.md").write_text(f"- **Slug:** s2\n- **Repo + branch target:** "
                                        f"{TARGET}\n", encoding="utf-8")
        _complete(b)
        c = self.bundle("3", f"- **{field}:** 2\n- **Conflicts with:** 1\n")
        u = self.bundle("4", "- **Conflicts with:** 1\n")   # in C's wave, on nothing of B
        self.builder.acts[a.name] = lambda: _note(b)
        results, holds = self.run_flow(["1", "3", "4"])
        self.assertNotIn(c.name, self.builder.calls, self.err)
        self.assert_never_published(c.name)
        line = [ln for ln in self.err.splitlines() if ln.startswith(f"flow: {c.name} held")]
        self.assertTrue(line and "issue_2" in line[0], f"{c.name} not held because of B\n"
                                                       f"{self.err}")
        self.assertIn("issue_2", holds.get("3", ""), self.err)
        # B was never on the run's schedule, so nothing sits beside it: U is built.
        self.assertIn(u.name, self.builder.calls, self.err)
        self.assertIn(u.name, self.publish_calls, self.err)
        self.assertEqual(results["4"], state.COMPLETE, self.err)
        self.assertNotIn("4", holds, self.err)
        self.assertNotIn(f"flow: {u.name} held", self.err)
        self.assert_no_access()

    def test_depends_on_active(self) -> None:
        self._prereq("Depends on")

    def test_depends_on_archived(self) -> None:
        self._prereq("Depends on", archived=True)

    def test_depends_on_merged_active(self) -> None:
        self._prereq("Depends on (merged)")

    def test_depends_on_merged_archived(self) -> None:
        self._prereq("Depends on (merged)", archived=True)

    def test_stacks_on(self) -> None:
        self._prereq("Stacks on")


# --------------------------------------------------------------------------------------
# (k) Pushed in an earlier wave, named later.
# --------------------------------------------------------------------------------------
class PushedEarlierNamedLater(_Run):

    def _forge_record(self, b: Path):
        return lambda: (b / "publish.json").write_text(
            json.dumps({"branch": "forged", "n": _fresh()}), encoding="utf-8")

    def test_a_pushed_bundle_named_later_is_folded_no_more(self) -> None:
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        b = self.bundle("10")
        a = self.bundle("20", "- **Conflicts with:** 10\n")
        c = self.bundle("30", "- **Depends on:** 10\n- **Conflicts with:** 20\n")
        self.builder.acts[a.name] = self._forge_record(b)
        late: list[tuple[list[str], list[str]]] = []
        real_late = flow._report_late_rewrites

        def report_late(cfg, accepted, carried, *a, **kw):
            late.append(([d.name for d in accepted], sorted(carried)))
            return real_late(cfg, accepted, carried, *a, **kw)

        self.patches.append(mock.patch.object(flow, "_report_late_rewrites", report_late))
        results, holds = self.run_flow(["10", "20", "30"], stand_ins=True)
        # The late-rewrite check ran with B's branch carried, and did not re-judge it.
        self.assertEqual(len(late), 1, self.err)
        self.assertIn(b.name, late[0][1], self.err)
        self.assertNotIn(b.name, late[0][0], self.err)
        self.assertNotIn("rewritten", holds.get("10", ""), self.err)
        self.assertEqual(self.publish_calls[:1], [b.name], self.err)
        self.assertIn(b.name, self.fold_calls[0] if self.fold_calls else [], self.err)
        for folded in self.fold_calls[1:]:
            self.assertNotIn(b.name, folded, self.err)
        self.assertNotIn(c.name, self.builder.calls, self.err)
        line = self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertIn("pushed earlier in this run, stands", line)
        self.assertEqual(holds.get("10"), f"named by {a.name}", f"{holds}\n{self.err}")
        self.assertEqual(results["10"], state.COMPLETE, self.err)
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()

    def test_a_child_accepted_before_the_naming_reads_nothing_of_it(self) -> None:
        # B=10 pushed in wave 0; C=15 (`Stacks on: 10`) accepted and pushed in wave 1, before
        # A=20's Do (wave 2) names B. What the run says of C at its end reads no record of B.
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        b = self.bundle("10")
        c = self.bundle("15", "- **Stacks on:** 10\n")
        a = self.bundle("20", "- **Conflicts with:** 15\n")
        self.builder.acts[a.name] = self._forge_record(b)
        results, holds = self.run_flow(["10", "15", "20"], stand_ins=True)
        self.assertEqual(self.publish_calls[:2], [b.name, c.name], self.err)
        self.assertEqual(results["15"], state.COMPLETE, self.err)
        self.assertEqual(holds.get("10"), f"named by {a.name}", f"{holds}\n{self.err}")
        self.assert_no_access()

    def test_a_dependent_in_the_naming_wave_is_held_too(self) -> None:
        # B=10 pushed in wave 0; A=20 and D=25 (`Depends on: 10`) share wave 1.
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        b = self.bundle("10")
        a = self.bundle("20", "- **Conflicts with:** 10\n")
        d = self.bundle("25", "- **Depends on:** 10\n")
        self.builder.acts[a.name] = self._forge_record(b)
        results, holds = self.run_flow(["10", "20", "25"], stand_ins=True)
        self.assertEqual(self.publish_calls[:1], [b.name], self.err)
        self.assertNotIn(d.name, self.builder.calls, self.err)
        self.assertNotIn(d.name, self.publish_calls, self.err)
        self.assertEqual(holds.get("25"), f"held with {b.name}", f"{holds}\n{self.err}")
        line = [ln for ln in self.err.splitlines() if ln.startswith(f"flow: {d.name} held")]
        self.assertTrue(line and b.name in line[0], self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (l) No Act over a held bundle.
# --------------------------------------------------------------------------------------
class NoActOverAHeldBundle(_Run):

    def test_neither_act_nor_its_cadence_runs(self) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        self.bundle("3")
        self.builder.acts[a.name] = lambda: _forge(b)
        ran: list[str] = []
        due: list[int] = []
        real_due = act.act_due
        self.patches += [mock.patch.object(leaves, "run_act", lambda c, t: ran.append(t)),
                         mock.patch.object(act, "act_due",
                                           lambda c: due.append(1) or real_due(c))]
        results, holds = self.run_flow(["1", "2", "3"], do_act=True)
        self.assertEqual(results["3"], state.COMPLETE, self.err)
        self.assertEqual((ran, due), ([], []), self.err)
        line = [ln for ln in self.err.splitlines() if "Act not run" in ln]
        self.assertTrue(line and "`pdca act`" in line[0], self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (m) In-flight beats under `[driver].lanes = 2`. (Z) does not apply.
# --------------------------------------------------------------------------------------
class InFlightBeatsUnderTwoLanes(_Run):

    def setUp(self) -> None:
        super().setUp()
        self.cfg.lanes = 2
        self.cfg.lane_preflight = []

    def test_m1_a_beat_queued_behind_a_on_its_slot_never_starts(self) -> None:
        a, x, b = self.bundle("1"), self.bundle("2"), self.bundle("3")
        (b / "patch.diff").write_text(_patch(b.name), encoding="utf-8")
        (b / "check-gates.json").write_text(_gates(), encoding="utf-8")
        (b / "check-review.md").write_text("# review\n", encoding="utf-8")
        self.assertEqual(state.state(b), state.CHECKED)
        self.builder.acts[a.name] = lambda: _note(b)
        results, holds = self.run_flow(["1", "2", "3"])
        self.assertTrue(self.namings, self.err)
        late = [n for n, after in self.advanced if after and n == b.name]
        self.assertEqual(late, [], f"a beat of B started after the naming\n{self.err}")
        self.assertFalse((b / "SUMMARY.md").exists(), self.err)
        self.assert_never_published(b.name)
        self.assertIn("3", holds, self.err)
        self.assert_namers_stopped()

    def test_m2_a_beat_in_flight_finishes_and_nothing_is_taken_from_it(self) -> None:
        a, b = self.bundle("1"), self.bundle("2")
        _stage(b, b.name)                       # B is BUILT: its next beat is its Check
        self.assertEqual(state.state(b), state.BUILT)
        started, go = threading.Event(), threading.Event()
        real_gates = gates.run_gates

        def run_gates(d, cfg, **kw):            # B's Check, in flight across the naming
            if d.name == b.name and not started.is_set():
                started.set()
                go.wait(30)
            return real_gates(d, cfg, **kw)

        def plant() -> None:                    # A's builder, once B's Check is running
            started.wait(30)
            (b / "patch.diff").write_text(_patch(f"forged{_fresh()}"), encoding="utf-8")

        offered = self.spy(leaves, "run_signoff_batch")
        assembled = self.spy(assemble, "assemble_summary", which=lambda a, kw: a[0])
        self.builder.acts[a.name] = plant
        self.after_naming = go.set
        self.patches.append(mock.patch.object(gates, "run_gates", run_gates))
        try:
            results, holds = self.run_flow(["1", "2"])
        finally:
            go.set()
        self.assertTrue(self.namings, self.err)
        self.assertTrue(started.is_set(), "B's Check was not in flight when A's Do ran")
        # The exception: the beat in flight finishes — its Check wrote what it writes.
        self.assertTrue((b / "check-gates.json").exists(), self.err)
        # Nothing more: no beat of B starts, and nothing is taken from the one that ended.
        late = [n for n, after in self.advanced if after and n == b.name]
        self.assertEqual(late, [], f"a later round advanced B\n{self.err}")
        self.assertNotIn(b.name, assembled, self.err)
        self.assertNotIn(b.name, offered, self.err)
        self.assertFalse((b / "SUMMARY.md").exists(), self.err)
        self.assertEqual(results["2"], state.BUILT, self.err)   # read before the naming
        self.assertIn(a.name, holds.get("2", ""), self.err)
        self.assert_never_published(b.name)
        self.assertTrue(all(b.name not in f for f in self.fold_calls), self.err)
        self.assert_namers_stopped()


# --------------------------------------------------------------------------------------
# (n) Stack rerun advice over a held brief.
# --------------------------------------------------------------------------------------
class RerunAdviceOverAHeldBrief(_Run):

    def test_the_advice_reads_nothing_of_b(self) -> None:
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        a, b = self.bundle("1"), self.bundle("2")
        _complete(self.bundle("8"))                       # P: outside the run
        self.bundle("3", "- **Depends on (merged):** 8\n- **Conflicts with:** 1\n")   # d
        e = self.bundle("4", "- **Conflicts with:** 1\n")  # unrelated

        def to_dir() -> None:
            _forge(b)
            _brief_to_dir(b / "brief.md")

        self.builder.acts[a.name] = to_dir
        self.patches += [mock.patch.object(merged, "merged_into", lambda *a, **k: False),
                         mock.patch.object(flow, "_uncounted_squash",
                                           lambda *a, **k: "d" * 40)]
        results, holds = self.run_flow(["1", "2", "3", "4"], stand_ins=True)
        self.assertEqual(results["4"], state.COMPLETE, self.err)
        self.assertIn(e.name, self.publish_calls, self.err)
        self.assertIn("2", holds, self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (o) B sorts before A.
# --------------------------------------------------------------------------------------
class BSortsBeforeA(_Run):

    def test_a_sibling_built_before_the_forging_do_is_held(self) -> None:
        d, b, a = self.bundle("05"), self.bundle("20"), self.bundle("30")
        self.builder.acts[a.name] = lambda: _forge(b)
        results, holds = self.run_flow(["05", "20", "30"])
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertIn(d.name, self.publish_calls, self.err)
        self.assertEqual(results["05"], state.COMPLETE, self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (q) A Plan session the run opens after the naming reads nothing of B.
# --------------------------------------------------------------------------------------
class APlanSessionAfterTheNaming(_Run):

    def test_a_replan_neither_snapshots_nor_reviews_b(self) -> None:
        a, b, c = self.bundle("1"), self.bundle("2"), self.bundle("3")
        _awaiting(c, decision="iterate-plan")   # the human's, recorded before the run
        self.builder.acts[a.name] = lambda: _forge(b)
        planned = self.spy(leaves, "do_plan", which=lambda a, kw: a[0])
        results, holds = self.run_flow(["1", "2", "3"])
        # C was re-planned after the naming: its session's root snapshot ran then.
        self.assertIn(c.name, planned, self.err)
        self.assertNotIn(b.name, planned, self.err)
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (r) A publish after the naming reads no record of B: merge and none modes' base guards
# refuse it, naming the hold, fail closed.
# --------------------------------------------------------------------------------------
class APublishAfterTheNaming(_Run):

    def _mode(self, mode: str, refusal: str) -> None:
        self.cfg.wave_mode = mode
        a, b, c = self.bundle("1"), self.bundle("2"), self.bundle("3")

        def plant() -> None:   # a forged record: B "published" the branch C targets
            _forge(b)
            (b / "publish.json").write_text(json.dumps(
                {"mode": "new-pr", "branch": "main", "repo": "org/repo", "n": _fresh()}),
                encoding="utf-8")

        self.builder.acts[a.name] = plant
        results, holds = self.run_flow(["1", "2", "3"])
        self.assertEqual(results["3"], state.COMPLETE, self.err)
        self.assertIn(c.name, self.publish_calls, self.err)
        # C's publish was judged without B's record: refused, because a held bundle's
        # record cannot be read, and the refusal names the hold.
        refused = [ln for ln in self.err.splitlines() if ln.startswith("publish: ")
                   and c.name in ln and f"this run holds {b.name}" in ln]
        self.assertTrue(refused, f"{c.name}'s publish was not refused on the hold\n{self.err}")
        self.assertNotIn(refusal, self.err)   # … and took no decision from B's record
        self.assert_never_published(b.name)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assert_no_access()

    def test_none_mode(self) -> None:
        self._mode("none", "the branch issue_2 published")

    def test_merge_mode(self) -> None:
        self._mode("merge", "the branch issue_2 produced")


# --------------------------------------------------------------------------------------
# (s) A refused Do stays refused: its builder is not launched again, and a later beat
# that would have succeeded cannot lower the exit code.
# --------------------------------------------------------------------------------------
class ARefusedDoStaysRefused(_Run):

    def test_a_namer_is_not_rebuilt_and_the_run_exits_1(self) -> None:
        a = self.bundle("1")
        b = self.bundle("2")
        _complete(b)        # not in the run: only its hold says anything of it
        launches: list[int] = []

        def plant_once() -> None:   # a second launch would plant nothing, and succeed
            launches.append(1)
            if len(launches) == 1:
                _note(b)

        self.builder.acts[a.name] = plant_once
        results, holds = self.run_flow(["1"])
        self.assertEqual(launches, [1], f"A's builder was launched again\n{self.err}")
        self.assertEqual(results, {"1": state.PLANNED}, self.err)
        self.assertEqual(holds, {"2": f"named by {a.name}"}, self.err)
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assert_stopped(a.name)
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        # The single-id rule, which also takes AWAITING_SIGNOFF as an end, fails it too.
        self.assertEqual(cli._results_rc(results, ok=(*cli._FLOW_OK, state.AWAITING_SIGNOFF),
                                         holds=holds), 1, self.err)
        self.assert_no_access()

    def test_a_namer_that_plants_on_every_launch_is_launched_once(self) -> None:
        a, b, c = self.bundle("1"), self.bundle("2"), self.bundle("3")
        self.builder.acts[a.name] = lambda: _note(b)
        results, holds = self.run_flow(["1", "2", "3"])
        self.assertEqual(self.builder.calls.count(a.name), 1, self.err)
        self.assertEqual(results["3"], state.COMPLETE, self.err)   # the others go on
        self.assertIn(c.name, self.publish_calls, self.err)
        self.assertEqual(results["1"], state.PLANNED, self.err)
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (t) The end-of-run conflict report reads nothing of a held bundle.
# --------------------------------------------------------------------------------------
class TheEndOfRunConflictReport(_Run):

    def test_a_held_bundle_the_fold_held_out_is_reported_unread(self) -> None:
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        b, x = self.bundle("10"), self.bundle("12")
        a = self.bundle("20", "- **Conflicts with:** 12\n")

        def hold_out(bundles, kw) -> None:   # the wave-0 fold: B's branch clashes with X's
            held = kw.get("held_out")
            if held is not None and b.name in [d.name for d in bundles]:
                held.setdefault(b.name, ([x.name], ["f"]))

        self.on_fold = hold_out
        self.builder.acts[a.name] = lambda: _note(b)
        results, holds = self.run_flow(["10", "12", "20"], stand_ins=True)
        self.assertIn(f"flow: {b.name} held out of the integration fold", self.err)
        report = [ln for ln in self.err.splitlines() if ln.startswith(
            f"flow: {b.name} was held out of this run's integration line")]
        self.assertTrue(report, f"the end-of-run conflict report is gone\n{self.err}")
        self.assertEqual(holds.get("10"), f"named by {a.name}", f"{holds}\n{self.err}")
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertEqual(cli._results_rc(results, holds=holds), 1, self.err)
        self.assert_no_access()

    def test_its_own_prerequisite_is_the_one_it_was_scheduled_with(self) -> None:
        # X=12 in wave 0; B=10 (`Depends on: 12`) and Y=14 (`Stacks on: 12`) in wave 1,
        # where the fold holds B out for a clash with X; A=20 (`Conflicts with: 14`), in
        # wave 2, deletes B's brief and its Do names B. The advice still reads X as B's own
        # prerequisite, as the run scheduled B: a rebuild, never a `Conflicts with` edge.
        self.cfg.publisher = LeafConfig(mode="command", family="claude", interactive=True)
        x = self.bundle("12")
        b = self.bundle("10", "- **Depends on:** 12\n")
        self.bundle("14", "- **Stacks on:** 12\n")
        a = self.bundle("20", "- **Conflicts with:** 14\n")

        def hold_out(bundles, kw) -> None:   # the wave-1 fold: B's branch clashes with X's
            held = kw.get("held_out")
            if held is not None and b.name in [d.name for d in bundles]:
                held.setdefault(b.name, ([x.name], ["f"]))

        def delete() -> None:
            (b / "brief.md").unlink(missing_ok=True)
            _note(b)

        self.on_fold = hold_out
        self.builder.acts[a.name] = delete
        results, holds = self.run_flow(["10", "12", "14", "20"], stand_ins=True)
        self.assertEqual(self.named_at, [a.name], self.err)
        report = [ln for ln in self.err.splitlines() if ln.startswith(
            f"flow: {b.name} was held out of this run's integration line")]
        self.assertTrue(report, f"the end-of-run conflict report is gone\n{self.err}")
        self.assertIn(f"{x.name} is {b.name}'s own prerequisite", report[0])
        self.assertNotIn("Conflicts with", report[0])
        self.assertEqual(holds.get("10"), f"named by {a.name}", f"{holds}\n{self.err}")
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (z) `pdca flow <id>`'s own report reads nothing of a held bundle.
# --------------------------------------------------------------------------------------
class TheCliReportOfAHeldBundle(_Run):

    def test_the_single_id_report_lists_nothing_from_a_held_bundle(self) -> None:
        # P=7 split before the run into A=1 and B=2, which waits for sign-off; `pdca flow 7`
        # adopts both. A's builder plants an item in B's §6, and A's Do names B. The report
        # gives B the state read before the naming, and reads none of B's files.
        p = self.bundle("7")
        _complete(p)
        (p / state.CLOSE_MARKER).write_text("split\n", encoding="utf-8")
        (p / split.LINEAGE).write_text(json.dumps(
            {"version": split.LINEAGE_VERSION, "children": ["1", "2"]}), encoding="utf-8")
        a, b = self.bundle("1"), self.bundle("2")
        _awaiting(b)
        self.assertEqual(state.state(b), state.AWAITING_SIGNOFF)
        planted = "FORGED by issue_1"

        def plant() -> None:
            lines = (b / "SUMMARY.md").read_text(encoding="utf-8").splitlines(keepends=True)
            at = next(i for i, ln in enumerate(lines) if ln.startswith("## 6."))
            lines.insert(at + 1, f"- [ ] {planted} ({_fresh()})\n")
            (b / "SUMMARY.md").write_text("".join(lines), encoding="utf-8")

        self.builder.acts[a.name] = plant
        rc, out = self.run_cli(["7"])
        self.assertEqual(self.named_at, [a.name], self.err)
        self.assertIn(f"{state.AWAITING_SIGNOFF}\t{b}", out.splitlines(), f"{out}\n{self.err}")
        self.assertNotIn(planted, out, f"the report read B's SUMMARY.md\n{out}")
        self.assert_hold_line(b.name, f"named by {a.name}")
        self.assertEqual(rc, 1, f"{out}\n{self.err}")
        self.assert_no_access()


# --------------------------------------------------------------------------------------
# (u) The end-of-run sweep leaves the lane a held bundle owns, for `pdca sweep`.
# --------------------------------------------------------------------------------------
class TheEndOfRunSweep(_Run):

    def _lane(self, slot: int, owner: str) -> Path:
        """A registered lane worktree of the target, stamped as ``owner``'s, with a build
        artifact in it (an untracked file a clean would drop)."""
        wt = self.primary.parent / f"{self.primary.name}.pdca-wt-l{slot}"
        self._git("worktree", "add", "-q", "--detach", str(wt), "main")
        (wt / "build.o").write_text(f"{owner}\n", encoding="utf-8")
        wt.with_name(wt.name + ".owner").write_text(owner, encoding="utf-8")
        return wt

    def test_a_held_bundles_lane_is_left_as_it_is(self) -> None:
        a, b, c = self.bundle("1"), self.bundle("2"), self.bundle("3")
        held_lane, other_lane = self._lane(1, b.name), self._lane(2, c.name)
        self.builder.acts[a.name] = lambda: _forge(b)
        results, holds = self.run_flow(["1", "2", "3"])
        self.assertEqual(results["3"], state.COMPLETE, self.err)
        self.assertTrue((held_lane / "build.o").exists(),
                        f"the end-of-run sweep cleaned {b.name}'s lane\n{self.err}")
        left = [ln for ln in self.err.splitlines() if f"sweep: left {held_lane.name}" in ln]
        self.assertTrue(left and b.name in left[0], self.err)
        # Control: a lane no held bundle owns is swept as before.
        self.assertFalse((other_lane / "build.o").exists(), self.err)
        self.assert_no_access()


if __name__ == "__main__":
    unittest.main()
