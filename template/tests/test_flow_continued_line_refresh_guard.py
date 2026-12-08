"""A re-issued run's refresh of its line is judged by the line texts and file modes folded
work put there (#894).

The carry's refresh (#893) merges the base into a line it continues, as the fold's last merge.
It was judged as the in-run folds judge a base merge (#623): a file counted as removed only when
it was back to its content where the line left the base. That missed a revert of a bundle's
lines once the base also edited the same file: the refresh was kept, the work was gone from the
line, and the run still said it carried that bundle. It counted the base's own changes as the
line's, so once the base reverted one of them every later refresh was dropped. It missed a
file mode a bundle set. And a file name that is not valid UTF-8 stopped the run with an error.

Now the refresh is kept iff, in every file the merge changes that folded work changed, each
counted line text (one with a letter or a digit) folded work added has at least as many copies
after the merge as before it, each one it removed has no more, the mode it gave the file
survives, and the file is not back to its content at the cut point: counts per file, never
where a line sits. Folded work is every commit a fold put on the line (reached from a non-first
parent of the line's first-parent chain, never one on the base's), plus each known bundle's own
first-parent commits down to the point its branch was recorded cut from, when its tip is on the
line (a bundle the base was fast-forwarded to). The base's own changes, and their reverts, never
cost the refresh. Names and contents are read as bytes, and so is what git prints about a
merge, in the refresh and in every fold; the in-run folds keep the path check, word for word.

These cases drive ``flow._drive_and_act`` against real git through the run helpers of
tests/test_flow_continued_line_refresh.py (child-1's, #893), loaded by path as that module loads
the ``StackFoldGit`` fixture of tests/test_integrate_stack_bases.py, whose helpers it reaches as
``cr.sb``. ``gh`` is stubbed. The in-run folds of (viii), and (xxii), are ``integrate.fold`` on
that fixture.

Only modules are imported (never a symbol the fix adds), so with the production change reverted
these cases still load and run, and fail on their assertions or on the error the old reads
raise.
    cd template && PYTHONPATH=src python3 -m unittest tests.test_flow_continued_line_refresh_guard
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import subprocess
import unittest
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import integrate, publish, state

_SPEC = importlib.util.spec_from_file_location(
    "continued_line_refresh", Path(__file__).with_name("test_flow_continued_line_refresh.py"))
cr = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cr)
sb = cr.sb                       # tests/test_integrate_stack_bases.py, loaded by path

BASE = cr.BASE                   # origin/main
# A file of twelve lines on main before the line is started. W and X each change one line of
# it on the line, far enough apart to merge cleanly.
SHARED = "".join(f"s{i}\n" for i in range(1, 13))
W_LINE, X_LINE = 2, 10
BATCH = ["W", "X", "D"]
TWICE = ["W", "X", "D", "E"]     # a batch re-run twice: D, then E
XWD = ["X", "W", "D"]            # (xviii): X folded first, W by the run's next fold
DWX = "- **Depends on:** W, X\n"
DX = "- **Depends on:** X\n"
# Names that are not valid UTF-8, as git holds them.
CAFE = b"caf\xe9.txt"
NFF = b"n\xff.txt"


def _edit(text: str, lines: dict[int, str]) -> str:
    """``text`` with each line number of ``lines`` (from 1) replaced."""
    rows = text.splitlines()
    for n, row in lines.items():
        rows[n - 1] = row
    return "".join(f"{r}\n" for r in rows)


def _shown(name: bytes) -> str:
    """``name`` as a warning prints it: a byte that is not UTF-8 is a replacement character."""
    return name.decode("utf-8", "replace")


def _gitb(repo: Path, *args: str | bytes, data: bytes | None = None) -> bytes:
    """``git -C repo args``' output as bytes: never decoded, so no name stops the fixture."""
    return subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True,
                          check=True).stdout


def _ways_out(line: str) -> tuple[str, ...]:
    """The steps a dropped removal gives: #893's, verbatim, and the way out of the accepted
    false alarm (a base that changed only its own copies of a text a bundle also added or
    removed), worded as the brief words it."""
    return ("The line keeps that work.",
            f"If {BASE} removed it by mistake, put it back on {BASE} (revert the revert), then "
            f"re-run.",
            "If the removal was meant, re-issue without the bundle whose work it is; deleting "
            f"{line} on origin builds on {BASE} without that work.",
            f"If {BASE} only added, removed or changed its own copies of these lines, the line "
            f"lost nothing of a bundle's: delete {line} on origin once this run ends, then "
            f"re-run, and the re-run starts the line from {BASE}.")


class RefreshGuard(unittest.TestCase):

    def setUp(self) -> None:
        self._fixture()

    def _fixture(self) -> None:
        """A history of its own: child-1's run helpers on a new real-git fixture, `gh`
        stubbed."""
        self.h = cr.ContinuedLineRefresh()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.fx, self.cfg = self.h.fx, self.h.cfg

    # -- histories -------------------------------------------------------------------------

    def _main(self, files: dict[str, str]) -> str:
        """The maintainer commits ``files`` on main; returns the commit."""
        return self.fx._push_from_human(files, to="main")

    def _shared_on_line(self, batch: list[str] = BATCH) -> str:
        """``shared.txt`` on main; W and X change one line of it each and are on the line of
        an earlier run of ``batch``. Returns the line's tip."""
        self._main({"shared.txt": SHARED})
        w = self.h._finished("W", {"shared.txt": _edit(SHARED, {W_LINE: "w"})})
        x = self.h._finished("X", {"shared.txt": _edit(SHARED, {X_LINE: "x"})})
        return self.h._earlier_fold([w, x], batch)

    def _w_and_x_on_line(self, w: dict[str, str], batch: list[str] = BATCH) -> str:
        """W (``w``) and X (``xx.txt``) on the line of an earlier run of ``batch``; returns
        the line's tip."""
        return self.h._earlier_fold([self.h._finished("W", w),
                                     self.h._finished("X", {"xx.txt": "x\n"})], batch)

    def _merged_and_reverted(self, iid: str) -> str:
        """Main merges ``iid``'s PR with a merge commit, then reverts that merge; returns the
        revert."""
        self.h._merge(iid)
        return self.fx._revert_on_main("-m", "1", "HEAD")

    def _w_fast_forwarded(self) -> str:
        """(xvii)'s history, set up as #893's (iii-b) (``_w_reverted_on_main(fast_forward=
        True)``) on (i)'s file: W and X on the line (returned); main is moved to W's own
        commit, which puts it on main's first-parent chain, then reverts it and edits another
        line of the same file. W's publish record keeps its ``cut_from``."""
        old = self._shared_on_line()
        head = self.fx._tip("fix/W")
        _gitb(self.fx.human, "fetch", "-q", "origin")
        _gitb(self.fx.human, "push", "-q", "origin",
              "refs/remotes/origin/fix/W:refs/heads/main")
        self.assertEqual(self.fx._tip("main"), head)
        self.h.gh["W"], self.h.merge_oid["W"] = "MERGED", head
        self.fx._revert_on_main(head)
        self._main({"shared.txt": _edit(SHARED, {W_LINE + 3: "m"})})
        return old

    def _commit_raw(self, branch: str, files: dict[bytes, bytes | None] | None = None, *,
                    off: str | None = None, chmod: dict[str, str] | None = None,
                    links: dict[str, str] | None = None, force: bool = False) -> str:
        """One commit on top of origin's ``off`` (default: ``branch``) in the scratch clone,
        pushed to ``branch``; returns it. Each of ``files`` is put under that name as these
        bytes through `git hash-object` / `update-index` (None: removed, `git rm`), so git
        gets the name exactly; then each ``chmod`` (``+x`` / ``-x``: the index entry's blob
        under the other mode, never re-read from the work tree) and each gitlink of ``links``
        (name → commit), as `git submodule` records one."""
        h = self.fx.human
        _gitb(h, "fetch", "-q", "origin")
        _gitb(h, "checkout", "-q", "-B", "scratch", off or f"origin/{branch}")
        for name, data in (files or {}).items():
            if data is None:
                _gitb(h, "rm", "-q", "-f", "--", b":(literal)" + name)
                continue
            blob = _gitb(h, "hash-object", "-w", "--stdin", data=data).strip()
            _gitb(h, "update-index", "--add", "--cacheinfo", b"100644", blob, name)
        for name, how in (chmod or {}).items():
            blob = _gitb(h, "ls-files", "-s", "--", f":(literal){name}").split()[1]
            _gitb(h, "update-index", "--cacheinfo", "100755" if how == "+x" else "100644",
                  blob, name)
        for name, commit in (links or {}).items():
            _gitb(h, "update-index", "--add", "--cacheinfo", "160000", commit, name)
        _gitb(h, "commit", "-q", "-s", "-m", f"commit for {branch}")
        _gitb(h, "push", "-q", *(["--force"] if force else []), "origin",
              f"HEAD:refs/heads/{branch}")
        _gitb(h, "reset", "-q", "--hard")             # the work tree as committed
        return _gitb(h, "rev-parse", "HEAD").decode().strip()

    def _finished_raw(self, iid: str, files: dict[bytes, bytes]) -> Path:
        """``iid`` finished in an earlier run, as child-1's ``_finished`` makes it, but its
        branch ``fix/<iid>``, cut from main, is one :meth:`_commit_raw` of ``files``."""
        d = self.cfg.bundle(iid)
        sb._brief(d)
        sb._accept(d)
        cut = self.fx._tip("main")
        self._commit_raw(f"fix/{iid}", files, off="origin/main")
        # C-quoted names: the patch is ASCII, as a bundle's patch.diff is read.
        (d / "patch.diff").write_bytes(_gitb(self.fx.origin, "-c", "core.quotePath=true",
                                             "diff", cut, f"fix/{iid}"))
        (d / "publish.json").write_text(json.dumps(
            {"mode": "new-pr", "branch": f"fix/{iid}", "base": "main", "repo": "org/repo",
             "pr_url": f"https://example.test/pr/{iid}", "cut_from": cut}), encoding="utf-8")
        self.assertEqual(state.state(d), state.COMPLETE)
        self.h.gh[iid] = "OPEN"
        return d

    def _line_by_hand(self, batch: list[str] | None, *iids: str) -> str:
        """An earlier run's line of ``batch`` as its fold makes it (main, then each of
        ``iids``' branches merged on top, signed off), but made by hand, so that with the
        production change reverted the old strict reads of that fold's own check of a bundle
        merge (``_keep_merge``) do not stop the history before the step under test. Returns
        its tip."""
        h, line = self.fx.human, integrate.integration_branch(self.cfg, "main", batch)
        _gitb(h, "fetch", "-q", "origin")
        _gitb(h, "checkout", "-q", "-B", "line", "origin/main")
        for iid in iids:
            _gitb(h, "merge", "-q", "--no-ff", "--signoff", "-m", f"pdca-integrate: issue_{iid}",
                  f"origin/fix/{iid}")
        _gitb(h, "push", "-q", "origin", f"HEAD:refs/heads/{line}")
        return _gitb(h, "rev-parse", "HEAD").decode().strip()

    def _quote_path_off(self) -> None:
        """``core.quotePath=false`` in the fold's checkout (its worktrees share the config)."""
        _gitb(self.fx.primary, "config", "core.quotePath", "false")

    def _mode(self, rev: str, name: str) -> str:
        """The mode git records for ``name`` in ``rev``'s tree."""
        return _gitb(self.fx.origin, "ls-tree", rev, "--", name).split()[0].decode()

    def _show(self, rev: str, name: bytes | str) -> str:
        """``name``'s content at ``rev`` on origin, read whatever its name's bytes."""
        path = name if isinstance(name, bytes) else name.encode()
        return _gitb(self.fx.origin, "show", f"{rev}:".encode() + path).decode()

    # -- runs ------------------------------------------------------------------------------

    def _drive(self, iid: str = "D", batch: list[str] = BATCH, extra: str = DWX) -> None:
        """A re-run of ``batch`` driving ``iid`` (``extra``: its edges), the line on origin."""
        self.h._run([self.h._planned(iid, extra)], batch)

    def _again(self, batch: list[str] = TWICE) -> None:
        """The next re-run of ``batch``, driving E (``Depends on: W, X``). D's PR is closed
        first, so this run carries W and X alone, as the run before did: it judges the refresh
        on the line as that run left it, with no bundle merge before it."""
        self.h.gh["D"] = "CLOSED"
        self._drive("E", batch)

    @contextlib.contextmanager
    def _no_bundle_merge(self) -> Iterator[None]:
        """No bundle branch is merged in the run: every carried branch is on the line already,
        and the dependent is the last wave, so nothing is folded after it. With the production
        change reverted, the step that fails is then the refresh's own, never the fold's check
        of a bundle merge (``_keep_merge``)."""
        with mock.patch.object(integrate, "_keep_merge") as keep:
            yield
        self.assertEqual(keep.call_args_list, [], "a bundle merge reached _keep_merge")

    @contextlib.contextmanager
    def _in_refresh(self, on_call) -> Iterator[list[int]]:
        """While ``integrate._refresh`` runs (wrapped, calling through), each call to
        ``subprocess.run`` goes to ``on_call(stub, args, *a, **kw)``, ``stub`` the one already
        installed (child-1's ``gh`` stub, which runs everything else for real); outside it,
        to ``stub`` alone. Yields the list of ``_refresh`` calls made (one entry per call)."""
        inside: list[int] = []
        ran: list[int] = []
        stub, refresh = self.h._gh_stub, integrate._refresh

        def run(args, *a, **kw):
            return on_call(stub, args, *a, **kw) if inside else stub(args, *a, **kw)

        def judged(*a, **kw):
            inside.append(1)
            ran.append(1)
            try:
                return refresh(*a, **kw)
            finally:
                inside.pop()

        self.h._gh_stub = run
        try:
            with mock.patch.object(integrate, "_refresh", side_effect=judged):
                yield ran
        finally:
            self.h._gh_stub = stub

    # -- what a re-run did -----------------------------------------------------------------

    def _dropped(self, lost: Sequence[str], *, carried: str = "issue_W, issue_X") -> str:
        """The brief's "dropped": ONE stderr line starting ``integrate: refresh dropped — ``,
        naming the line, origin/main, each file of ``lost`` with whose work it held, and the
        ways out; ``carried`` said; origin/main's tip not below the line's tip. Returns that
        line."""
        said = self.h._dropped(*lost, *_ways_out(self.h.line))
        self.assertIn(f"flow: carried {carried} (finished in an earlier run)", self.h.err)
        for wrong in ("a git step failed", "loses no", "no bundle's work",
                      "came onto the line from"):
            self.assertNotIn(wrong, said)
        return said

    def _kept(self, iid: str = "D") -> str:
        """The brief's "kept": no warning, and ``iid`` built on a tip that has origin/main's
        tip. Returns that tip."""
        self.assertNotIn("refresh dropped", self.h.err)
        t = self.h._built_on(iid)
        self.assertTrue(self.fx._ancestor(self.fx._tip("main"), t), self.h.err)
        return t

    # -- (i) a revert plus an edit beside it ----------------------------------------------

    def test_i_a_revert_of_w_beside_a_base_edit_drops_the_refresh(self):
        old = self._shared_on_line()
        self._merged_and_reverted("W")
        self._main({"shared.txt": _edit(SHARED, {W_LINE + 1: "m"})})
        self._drive()
        said = self._dropped(["shared.txt (issue_W)", "would remove issue_W's work"])
        # Two kinds of loss in one file: two clauses.
        self.assertIn("the lines put in shared.txt (issue_W) would be gone or changed", said)
        self.assertIn("the lines taken out of shared.txt (issue_W) would come back", said)
        self.assertNotIn("issue_X", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "shared.txt"), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    def test_i_a_revert_of_x_beside_a_base_edit_drops_the_refresh_naming_x(self):
        old = self._shared_on_line()
        self._merged_and_reverted("X")
        self._main({"shared.txt": _edit(SHARED, {X_LINE - 1: "m"})})
        self._drive()
        said = self._dropped(["shared.txt (issue_X)", "would remove issue_X's work"])
        self.assertNotIn("issue_W", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "shared.txt"), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    # -- (ii) a text the file holds many times ----------------------------------------------

    def test_ii_a_reverted_line_of_repeated_text_is_counted(self):
        # The merged file still holds nine `alpha`s, so "is the text there" would pass; the
        # line as found has ten.
        rep = "alpha\nbeta\n" * 9
        self._main({"rep.txt": rep})
        rows = rep.splitlines()
        w = self.h._finished("W", {"rep.txt": "".join(
            f"{r}\n" for r in [*rows[:3], "alpha", *rows[3:]])})          # inside pair 2
        x = self.h._finished("X", {"rep.txt": _edit(rep, {16: "gamma"})})   # pair 8's beta
        old = self.h._earlier_fold([w, x], BATCH)
        self._merged_and_reverted("W")
        self._drive()
        said = self._dropped(["rep.txt (issue_W)"])
        self.assertNotIn("issue_X", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        text = self.fx._show(t, "rep.txt")
        self.assertEqual(text.splitlines().count("alpha"), 10)
        self.assertIn("gamma\n", text)

    def test_ii_b_a_reverted_cherry_pick_where_the_text_repeats_drops_the_next_refresh(self):
        # Round 7's history. Main takes W's second `c` as a cherry-pick while W's PR stays
        # open: re-run 1's merge changes no file, kept. Main reverts the pick and adds a `b` on
        # top: re-run 2's merge would make dup.txt `b b b b c b a z`, one `c` where the line
        # has two. Re-run 2 drives E (D's PR closed), so "the tip D is built on" is E's.
        self._main({"dup.txt": "b\nb\nb\nc\nb\na\na\n"})
        w = self.h._finished("W", {"dup.txt": "b\nb\nb\nc\nc\nb\na\na\n"})
        x = self.h._finished("X", {"dup.txt": "b\nb\nb\nc\nb\na\nz\n"})
        self.h._earlier_fold([w, x], TWICE)
        h = self.fx.human
        _gitb(h, "fetch", "-q", "origin")
        _gitb(h, "checkout", "-q", "-B", "main", "origin/main")
        _gitb(h, "cherry-pick", "-x", "origin/fix/W")   # -x: never the very commit it copies
        _gitb(h, "push", "-q", "origin", "main")
        pick = self.fx._tip("main")
        self.assertFalse(self.fx._ancestor(self.fx._tip("fix/W"), pick))
        self._drive("D", TWICE)
        self._kept()
        self.fx._revert_on_main(pick)
        self._main({"dup.txt": "b\nb\nb\nb\nc\nb\na\na\n"})
        self._again()
        said = self._dropped(["dup.txt (issue_W)"])
        self.assertNotIn("issue_X", said)
        self.assertEqual(self.fx._show(self.h._built_on("E"), "dup.txt"),
                         "b\nb\nb\nc\nc\nb\na\nz\n")

    # -- (iii) the base reverts a change of its own -----------------------------------------

    def test_iii_a_revert_of_the_bases_own_change_keeps_the_refresh(self):
        self._main({"x.txt": "x1\n"})
        self._w_and_x_on_line({"w.txt": "w\n"}, TWICE)
        self._main({"x.txt": "x2\n"})                 # no bundle touched x.txt
        self._drive("D", TWICE)
        self.assertEqual(self.fx._show(self._kept(), "x.txt"), "x2\n")
        self.fx._revert_on_main("HEAD")
        self._again()
        t = self._kept("E")
        self.assertEqual(self.fx._show(t, "x.txt"), "x1\n")
        self.assertEqual(self.fx._show(t, "w.txt"), "w\n")

    # -- (iv) the base edits a bundle's line on purpose -------------------------------------

    def test_iv_a_base_edit_of_ws_line_is_refused_on_every_re_run(self):
        old = self._shared_on_line(TWICE)
        self.h._merge("W")
        self._main({"shared.txt": _edit(SHARED, {W_LINE: "m"})})
        self._drive("D", TWICE)
        first = self._dropped(["shared.txt (issue_W)"])
        self.assertEqual(self.h._built_on("D"), old)
        self._again()                                 # nothing changed: refused again
        self.assertEqual(self._dropped(["shared.txt (issue_W)"]), first)
        t = self.h._built_on("E")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "shared.txt"), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    # -- (v) the base edits beside a bundle's lines -----------------------------------------

    def test_v_a_base_edit_beside_ws_lines_keeps_the_refresh(self):
        self._shared_on_line()
        self._main({"shared.txt": _edit(SHARED, {6: "m"})})
        self._drive()
        self.assertEqual(self.fx._show(self._kept(), "shared.txt"),
                         _edit(SHARED, {W_LINE: "w", 6: "m", X_LINE: "x"}))

    # -- (vi) a squash merge reverted after a kept refresh ----------------------------------

    def test_vi_a_squash_reverted_after_a_kept_refresh_drops_the_next(self):
        # Main squash-merges W's PR: one commit of main's own, W's head never on main. The
        # squash's content is the line's, so re-run 1's merge changes no file: kept. Main then
        # reverts the squash and edits beside W's line. W's own commit on the line is folded
        # work all the same, so re-run 2 is dropped, naming W, with no squash step, and the
        # refresh asks the host nothing.
        self._shared_on_line(TWICE)
        h = self.fx.human
        _gitb(h, "fetch", "-q", "origin")
        _gitb(h, "checkout", "-q", "-B", "main", "origin/main")
        _gitb(h, "merge", "-q", "--squash", "origin/fix/W")
        _gitb(h, "commit", "-q", "-s", "-m", "fix W (#W)")
        _gitb(h, "push", "-q", "origin", "main")
        squash = self.fx._tip("main")
        self.h.gh["W"], self.h.merge_oid["W"] = "MERGED", squash
        self.assertFalse(self.fx._ancestor(self.fx._tip("fix/W"), squash))
        self._drive("D", TWICE)
        self._kept()
        self.fx._revert_on_main(squash)
        self._main({"shared.txt": _edit(SHARED, {W_LINE + 1: "m"})})
        asked: list[list[str]] = []          # `gh` calls made while the refresh runs

        def gh(stub, args, *a, **kw):
            if isinstance(args, list) and args[:1] == ["gh"]:
                asked.append(list(args))
            return stub(args, *a, **kw)

        with self._in_refresh(gh) as ran:
            self._again()
        self.assertEqual(len(ran), 1)
        self.assertEqual(asked, [])
        said = self._dropped(["shared.txt (issue_W)"])
        for wrong in ("issue_X", "squash", "stack mode needs merge commits"):
            self.assertNotIn(wrong, said)
        self.assertEqual(self.fx._show(self.h._built_on("E"), "shared.txt"),
                         _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    # -- (vii) file names that are not valid UTF-8, or hold a control character ----------

    def test_vii_a_a_non_utf8_name_on_the_base_never_raises(self):
        self._w_and_x_on_line({"w.txt": "w\n"}, TWICE)
        self._commit_raw("main", {CAFE: b"c1\n"})
        self.assertIn(CAFE, _gitb(self.fx.origin, "ls-tree", "-z", "--name-only", "main")
                      .split(b"\0"))                 # the bytes, not a repaired name
        with self._no_bundle_merge():
            self._drive("D", TWICE)                  # returns: nothing raised
        self._kept()
        self._commit_raw("main", {CAFE: b"c2\n"})
        with self._no_bundle_merge():
            self._again()
        self.assertEqual(self._show(self._kept("E"), CAFE), "c2\n")

    def test_vii_b_a_bundles_line_in_a_non_utf8_name_is_kept_and_named(self):
        self._commit_raw("main", {NFF: b"base1\n"})
        self._finished_raw("W", {NFF: b"base1\nw1\n"})                  # W appends `w1`
        self.h._finished("X", {"xx.txt": "x\n"})
        old = self._line_by_hand(BATCH, "W", "X")
        self._merged_and_reverted("W")
        self._commit_raw("main", {NFF: b"base2\n"})
        with self._no_bundle_merge():
            self._drive()
        said = self._dropped([f"{_shown(NFF)} (issue_W)"])
        self.assertNotIn("issue_X", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self._show(t, NFF), "base1\nw1\n")

    def test_vii_c_a_non_utf8_name_never_stops_the_refresh_merge_with_quotepath_off(self):
        # With `core.quotePath` off, git prints such a name as its bytes, here in the summary
        # of the files the refresh's merge changed (Codex's #966 repro).
        self._w_and_x_on_line({"w.txt": "w\n"})
        self._quote_path_off()
        self._commit_raw("main", {CAFE: b"c1\n"})
        with self._no_bundle_merge():
            self._drive()                             # returns: nothing raised
        self.assertEqual(self._show(self._kept(), CAFE), "c1\n")

    def test_vii_d_a_conflict_in_a_non_utf8_name_is_said_not_raised(self):
        # W and main change the same line of caf\xe9.txt: the refresh conflicts there, and git
        # prints the name as its bytes in its own output and in the list of conflicting paths.
        self._commit_raw("main", {CAFE: b"c1\nc2\n"})
        self._finished_raw("W", {CAFE: b"c1\nw2\n"})
        self.h._finished("X", {"xx.txt": "x\n"})
        old = self._line_by_hand(BATCH, "W", "X")
        self._commit_raw("main", {CAFE: b"c1\nm2\n"})
        self._quote_path_off()
        with self._no_bundle_merge():
            self._drive()
        cafe = _shown(CAFE)
        said = self.h._dropped(f"it does not merge onto {self.h.line} (conflicts in {cafe}); "
                               f"update the PR branch that changed {cafe} from {BASE} "
                               f"(resolving the conflict), then re-run.")
        self.assertNotIn("a git step failed", said)
        self.assertIn("flow: carried issue_W, issue_X (finished in an earlier run)", self.h.err)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self._show(t, CAFE), "c1\nw2\n")

    def test_vii_e_a_non_utf8_name_both_sides_changed_merges_with_git_defaults(self):
        # W and main change different lines of n\xff.txt: git merges the file's content and
        # says so ("Auto-merging <name>"), naming it as its bytes whatever `core.quotePath`
        # says.
        self._commit_raw("main", {NFF: b"n1\nn2\nn3\nn4\nn5\n"})
        self._finished_raw("W", {NFF: b"w1\nn2\nn3\nn4\nn5\n"})
        self.h._finished("X", {"xx.txt": "x\n"})
        self._line_by_hand(BATCH, "W", "X")
        self._commit_raw("main", {NFF: b"n1\nn2\nn3\nn4\nm5\n"})
        with self._no_bundle_merge():
            self._drive()                             # returns: nothing raised
        self.assertEqual(self._show(self._kept(), NFF), "w1\nn2\nn3\nn4\nm5\n")

    def test_vii_f_a_newline_in_a_name_keeps_the_warning_on_one_line(self):
        name = b"shared\nfile.txt"
        self._commit_raw("main", {name: SHARED.encode()})
        w = self._finished_raw("W", {name: _edit(SHARED, {W_LINE: "w"}).encode()})
        x = self._finished_raw("X", {name: _edit(SHARED, {X_LINE: "x"}).encode()})
        old = self.h._earlier_fold([w, x], BATCH)     # a valid UTF-8 name: the real fold
        self._merged_and_reverted("W")
        self._commit_raw("main", {name: _edit(SHARED, {W_LINE + 1: "m"}).encode()})
        self._drive()
        # One physical line, the owner and the ways out on it (`_dropped` reads the lines).
        said = self._dropped(["shared\\nfile.txt (issue_W)"])
        self.assertNotIn("\n", said)
        self.assertEqual([x for x in self.h.err.splitlines() if x.startswith("file.txt")], [])
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self._show(t, name), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    # -- (viii) the in-run folds keep the path check, word for word --------------------------

    def test_viii_a_gone_branch_taking_the_base_in_refuses_as_before(self):
        a, t1, head, _revert = self.fx._fixup_merged_then_reverted()
        b = self.fx._publish("B", {"b.txt": "b\n"})
        with sb._merged_heads({"A": head}), redirect_stderr(io.StringIO()), \
                self.assertRaises(integrate.IntegrationError) as ctx:
            integrate.fold(self.cfg, [a, b], folded_this_run={sb.TARGET: t1})
        line = sb.LINE
        self.assertEqual(str(ctx.exception), (
            f"issue_A's branch origin/fix/A is gone and its PR merged at {head[:12]}, which "
            f"{line} does not have, but taking origin/main in would remove issue_A's work "
            f"from {line}: a.txt (issue_A) would go back to how origin/main had it before the "
            f"line changed it (a revert on origin/main?). Not building the next wave on a "
            f"line without that work — get it back into origin/main, or restore "
            f"origin/fix/A, then re-run"))
        self.assertEqual(self.fx._tip(line), t1)

    def test_viii_a_branch_bringing_a_revert_refuses_as_before(self):
        a = self.fx._publish("A", {"a.txt": "a\n"})
        integrate.fold(self.cfg, [a], folded_this_run={})
        t1 = self.fx._tip(sb.LINE)
        self.fx._merge_pr("A")
        self.fx._revert_on_main("-m", "1", "HEAD")
        b = self.fx._publish("B", {"b.txt": "b\n"})        # cut from the reverted main
        with redirect_stderr(io.StringIO()), \
                self.assertRaises(integrate.IntegrationError) as ctx:
            integrate.fold(self.cfg, [a, b], folded_this_run={sb.TARGET: t1})
        line = sb.LINE
        self.assertEqual(str(ctx.exception), (
            f"merging issue_B's branch origin/fix/B would remove issue_A's work from {line}: "
            f"a.txt (issue_A) would go back to how origin/main had it before the line changed "
            f"it, and that change is not one of issue_B's own commits: its branch brings it "
            f"in (cut from, or updated from, origin/main after a revert there?). Not building "
            f"the next wave on a line without that work — put it back on origin/fix/B "
            f"(revert the revert there, or update it from origin/main once origin/main has "
            f"the work again), then re-run"))
        self.assertEqual(self.fx._tip(line), t1)

    # -- (viii-b) a wave fold's merges read git's output as bytes ----------------------------

    def _wave_fold_line(self, name: bytes, line5: bytes) -> tuple[str, str]:
        """``name`` (five lines) on main; the line of batch [Q, P] has Q's change of its
        line 5 to ``line5``, merged by hand (see :meth:`_line_by_hand`). Returns the line and
        its tip."""
        self._commit_raw("main", {name: b"n1\nn2\nn3\nn4\nn5\n"})
        self._finished_raw("Q", {name: b"n1\nn2\nn3\nn4\n" + line5 + b"\n"})
        return (integrate.integration_branch(self.cfg, "main", ["Q", "P"]),
                self._line_by_hand(["Q", "P"], "Q"))

    def test_viii_b_a_wave_folds_auto_merge_of_a_non_utf8_name_is_judged_and_kept(self):
        # P and the line change different lines of n\xff.txt: `git merge` merges them and
        # prints "Auto-merging n\xff.txt" as its bytes under git's defaults. The fold's check
        # of that bundle merge (`_keep_merge`, spied on, calling through) must run on it and
        # pass: the merge is kept, with both changes, and pushed.
        line, tip = self._wave_fold_line(NFF, b"q5")
        p = self._finished_raw("P", {NFF: b"p1\nn2\nn3\nn4\nn5\n"})
        with mock.patch.object(integrate, "_keep_merge", wraps=integrate._keep_merge) as keep, \
                redirect_stderr(io.StringIO()):
            integrate.fold(self.cfg, [p], folded_this_run={sb.TARGET: tip}, batch=["Q", "P"])
        self.assertIn("issue_P", [c.args[2].name for c in keep.call_args_list])
        top = self.fx._tip(line)
        self.assertTrue(self.fx._ancestor(tip, top))
        self.assertEqual(self._show(top, NFF), "p1\nn2\nn3\nn4\nq5\n")
        self.assertEqual(_gitb(self.fx.origin, "rev-parse", f"{top}^2").decode().strip(),
                         self.fx._tip("fix/P"))

    def test_viii_b_a_wave_folds_conflict_in_a_non_utf8_name_is_named_not_raised(self):
        line, tip = self._wave_fold_line(NFF, b"q5")
        p = self._finished_raw("P", {NFF: b"n1\nn2\nn3\nn4\np5\n"})      # Q's line too
        skipped: dict[str, str] = {}
        with redirect_stderr(io.StringIO()):
            integrate.fold(self.cfg, [p], folded_this_run={sb.TARGET: tip}, batch=["Q", "P"],
                           skipped=skipped)
        self.assertEqual(skipped, {"issue_P": (
            f"issue_P's branch origin/fix/P does not merge cleanly onto {line} (conflicts in "
            f"{_shown(NFF)}) — an undeclared cross-wave overlap; declare the conflict / "
            f"re-order, then re-run")})
        self.assertEqual(self.fx._tip(line), tip)       # nothing merged, nothing pushed

    def test_viii_b_a_wave_folds_conflict_text_is_unchanged_for_an_ascii_name(self):
        line, tip = self._wave_fold_line(b"a.txt", b"q5")
        p = self._finished_raw("P", {b"a.txt": b"n1\nn2\nn3\nn4\np5\n"})
        skipped: dict[str, str] = {}
        with redirect_stderr(io.StringIO()):
            integrate.fold(self.cfg, [p], folded_this_run={sb.TARGET: tip}, batch=["Q", "P"],
                           skipped=skipped)
        self.assertEqual(skipped, {"issue_P": (
            f"issue_P's branch origin/fix/P does not merge cleanly onto {line} (conflicts in "
            f"a.txt) — an undeclared cross-wave overlap; declare the conflict / re-order, then "
            f"re-run")})

    def test_viii_b_a_wave_folds_conflict_text_is_unchanged_for_an_ascii_name_git_quotes(self):
        # A tab, a space and double quotes: git quoted this name in the list it printed
        # before the list was read NUL-separated, and the text still names it so.
        name = b'a\tb "c".txt'
        line, tip = self._wave_fold_line(name, b"q5")
        p = self._finished_raw("P", {name: b"n1\nn2\nn3\nn4\np5\n"})
        skipped: dict[str, str] = {}
        with redirect_stderr(io.StringIO()):
            integrate.fold(self.cfg, [p], folded_this_run={sb.TARGET: tip}, batch=["Q", "P"],
                           skipped=skipped)
        self.assertEqual(skipped, {"issue_P": (
            f"issue_P's branch origin/fix/P does not merge cleanly onto {line} (conflicts in "
            f'"a\\tb \\"c\\".txt") — an undeclared cross-wave overlap; declare the conflict / '
            f"re-order, then re-run")})

    # -- (viii-c) the bundle-merge refusal, a non-UTF-8 name -----------------------------------

    def test_viii_c_a_branch_bringing_a_revert_of_a_non_utf8_name_is_refused_on_one_line(self):
        # (viii)'s `_keep_merge` refusal, the reverted file named n\xff.txt. A's line is made
        # by hand (see `_line_by_hand`); B, cut from main after the revert, brings it in.
        a = self._finished_raw("A", {NFF: b"a\n"})
        t1 = self._line_by_hand(None, "A")
        self.fx._merge_pr("A")
        self.fx._revert_on_main("-m", "1", "HEAD")
        b = self.fx._publish("B", {"b.txt": "b\n"})
        skipped: dict[str, str] = {}
        with redirect_stderr(io.StringIO()):
            integrate.fold(self.cfg, [a, b], folded_this_run={sb.TARGET: t1}, skipped=skipped)
        line = sb.LINE
        self.assertEqual(skipped, {"issue_B": (
            f"merging issue_B's branch origin/fix/B would remove issue_A's work from {line}: "
            f"{_shown(NFF)} (issue_A) would go back to how origin/main had it before the line "
            f"changed it, and that change is not one of issue_B's own commits: its branch "
            f"brings it in (cut from, or updated from, origin/main after a revert there?). Not "
            f"building the next wave on a line without that work — put it back on "
            f"origin/fix/B (revert the revert there, or update it from origin/main once "
            f"origin/main has the work again), then re-run")})
        self.assertNotIn("\n", skipped["issue_B"])
        self.assertEqual(self._show(self.fx._tip(line), NFF), "a\n")     # the line keeps it

    # -- (ix) a bundle whose work is a removal -----------------------------------------------

    def test_ix_a_reverted_removal_drops_the_refresh(self):
        self._main({"del.txt": "d1\nd2\nd3\n", "gone.txt": "g\n"})
        w = self.h._finished("W", {"del.txt": "d1\nd3\n"})
        self._commit_raw("fix/W", {b"gone.txt": None})
        x = self.h._finished("X", {"xx.txt": "x\n"})
        old = self.h._earlier_fold([w, x], BATCH)
        self._merged_and_reverted("W")
        self._drive()
        self._dropped(["del.txt (issue_W)", "gone.txt (issue_W)", "would remove issue_W's work"])
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "del.txt"), "d1\nd3\n")
        self.assertNotEqual(sb._run(self.fx.origin, "cat-file", "-e", f"{t}:gone.txt")
                            .returncode, 0)

    def test_ix_b_a_reverted_removal_beside_another_base_edit_drops_the_refresh(self):
        # del2.txt is not back to its content at the cut point (main edited another line of
        # it), but the text `old` that W removed comes back.
        self._main({"del2.txt": "k1\nold\nk3\nk4\nk5\nk6\n"})
        old = self._w_and_x_on_line({"del2.txt": "k1\nk3\nk4\nk5\nk6\n"})
        self._merged_and_reverted("W")
        self._main({"del2.txt": "k1\nold\nk3\nk4\nk5\nm6\n"})
        self._drive()
        said = self._dropped(["del2.txt (issue_W)"])
        self.assertIn("the lines taken out of del2.txt (issue_W) would come back", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "del2.txt"), "k1\nk3\nk4\nk5\nk6\n")

    # -- (x) a branch rewritten after its PR merged ------------------------------------------

    def test_x_a_rewritten_branch_is_folded_work_no_bundle_is_named_for(self):
        # Main merged W's PR at h1; W's branch is then force-pushed to h2 (no commit of h1 on
        # it), the PR still recorded merged at h1. W's commit on the line is folded work all
        # the same, so main's revert of it beside an edit drops the refresh. W's branch reads
        # as h2, which is not on the line: no bundle can be named for that work. The carry
        # does not carry W (its tip is not the judged head, #653), so D builds on X.
        self._main({"shared.txt": SHARED})
        cut = self.fx._tip("main")
        w = self.h._finished("W", {"shared.txt": _edit(SHARED, {W_LINE: "w"})})
        x = self.h._finished("X", {"shared.txt": _edit(SHARED, {X_LINE: "x"})})
        old = self.h._earlier_fold([w, x], BATCH)
        h1 = self.fx._tip("fix/W")
        self.h._merge("W")
        h2 = self.fx._push_from_human({"shared.txt": _edit(SHARED, {W_LINE: "w"})},
                                      to="fix/W", off=cut, force=True)
        self.assertFalse(self.fx._ancestor(h1, h2))
        self.fx._revert_on_main("-m", "1", "HEAD")
        self._main({"shared.txt": _edit(SHARED, {W_LINE + 3: "m"})})
        stub = self.h._gh_stub

        def gh(args, *a, **kw):                       # the PR is recorded as merged at h1
            r = stub(args, *a, **kw)
            if isinstance(args, list) and args[:1] == ["gh"] and str(args[3]).endswith("/W"):
                r = subprocess.CompletedProcess(args, 0, r.stdout.replace(h2, h1), "")
            return r

        self.h._gh_stub = gh
        self._drive(extra=DX)
        self.assertEqual(_gitb(self.fx.primary, "rev-parse", "refs/remotes/origin/fix/W")
                         .decode().strip(), h2)
        said = self._dropped(["shared.txt (folded work)", "would remove folded work"],
                             carried="issue_X")
        self.assertNotIn("issue_W", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "shared.txt"), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    # -- (xi) an owner with no record --------------------------------------------------------

    def test_xi_work_of_an_owner_with_no_record_is_still_folded_work(self):
        # W's publish record is gone and the host fails for W: the carry cannot carry W, so D
        # builds on X alone. W's commit on the line is folded work all the same.
        old = self._shared_on_line()
        self._merged_and_reverted("W")
        self._main({"shared.txt": _edit(SHARED, {W_LINE + 1: "m"})})
        (self.cfg.bundle("W") / "publish.json").unlink()
        stub = self.h._gh_stub

        def gh(args, *a, **kw):
            if isinstance(args, list) and args[:1] == ["gh"] and str(args[3]).endswith("/W"):
                return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
            return stub(args, *a, **kw)

        self.h._gh_stub = gh
        self._drive(extra=DX)
        said = self._dropped(["shared.txt (folded work)", "would remove folded work"],
                             carried="issue_X")
        self.assertNotIn("issue_W", said)
        self.assertIn("no PR with a pushed branch on record", self.h._not_carried("W"))
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "shared.txt"), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    # -- (xii) uncounted lines -----------------------------------------------------------------

    def test_xii_blank_lines_are_not_counted(self):
        doc = "# Title\n\nIntro.\n\nBody one.\n\nBody two.\n\nEnd.\n"
        self._main({"doc.md": doc})
        ws = "# Title\n\nIntro.\n\nBody one.\n\nW one.\nW two.\n\nBody two.\n\nEnd.\n"
        self._w_and_x_on_line({"doc.md": ws})
        self._main({"doc.md": doc.replace("# Title\n\n", "# Title\n")})   # a blank line
        self._drive()
        self.assertEqual(self.fx._show(self._kept(), "doc.md"),
                         ws.replace("# Title\n\n", "# Title\n"))

    # -- (xiii) the accepted false alarm -----------------------------------------------------

    def test_xiii_a_base_deleting_its_own_copy_of_a_bundles_text_is_refused(self):
        # W adds a `return None` to f.py, which held one from main already; main deletes its
        # own (not W's). The count cannot tell the two apart, so the refresh is dropped: the
        # documented cost, with deleting the line as its way out (`_ways_out`).
        base = "def a():\n    return None\n\n\ndef c():\n    pass\n"
        self._main({"f.py": base})
        ws = base + "\n\ndef b():\n    return None\n"
        old = self._w_and_x_on_line({"f.py": ws})
        self._main({"f.py": base.replace("return None", "pass")})
        self._drive()
        self._dropped(["f.py (issue_W)"])
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "f.py"), ws)

    # -- (xiv) the way out, followed --------------------------------------------------------

    def test_xiv_putting_ws_lines_back_on_main_ends_the_refusal(self):
        # (i)'s refusal, with main's edit one line further off, so that main's revert of its
        # revert applies cleanly; then main reverts its revert, which puts W's line back, and
        # the next refresh is kept.
        self._shared_on_line(TWICE)
        revert = self._merged_and_reverted("W")
        self._main({"shared.txt": _edit(SHARED, {W_LINE + 2: "m"})})
        self._drive("D", TWICE)
        self._dropped(["shared.txt (issue_W)"])
        self.fx._revert_on_main(revert)
        self._again()
        self.assertEqual(self.fx._show(self._kept("E"), "shared.txt"),
                         _edit(SHARED, {W_LINE: "w", W_LINE + 2: "m", X_LINE: "x"}))

    # -- (xv) a submodule's commit -----------------------------------------------------------

    def test_xv_a_submodule_commit_a_bundle_set_is_one_line_of_its(self):
        # W moves the submodule `sub` from A to B; main merges W, then moves it to C. The
        # repo's `.gitmodules` says to ignore the submodule, which hides it from a plain diff:
        # the check still sees W's commit go, and refuses with the removal warning.
        a, b, c = "1" * 40, "2" * 40, "3" * 40
        self._main({".gitmodules": '[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n'
                                   "\tignore = all\n"})
        self._commit_raw("main", links={"sub": a})
        w = self.h._finished("W", {"w.txt": "w\n"})
        mine = self._commit_raw("fix/W", links={"sub": b})
        x = self.h._finished("X", {"xx.txt": "x\n"})
        self.h._earlier_fold([w, x], BATCH)
        self.h._merge("W")
        self._commit_raw("main", links={"sub": c})
        self._drive()
        self._dropped(["sub (issue_W)", "would remove issue_W's work"])
        t = self.h._built_on("D")
        self.assertEqual(sb._git(self.fx.origin, "rev-parse", f"{t}:sub").strip(), b)
        self.assertTrue(self.fx._ancestor(mine, t))

    # -- (xvi) a file's mode -----------------------------------------------------------------

    def test_xvi_a_a_mode_a_bundle_set_is_kept_as_its_lines_are(self):
        # W makes run.sh executable, a commit that changes only its mode; main merges W, then
        # takes the bit off and adds a line. W put no line text there and the file is not back
        # to its content at the cut point, so only the mode says W's work would go.
        self._main({"run.sh": "#!/bin/sh\necho a\n"})
        w = self.h._finished("W", {"w.txt": "w\n"})
        self._commit_raw("fix/W", chmod={"run.sh": "+x"})
        x = self.h._finished("X", {"xx.txt": "x\n"})
        old = self.h._earlier_fold([w, x], BATCH)
        self.h._merge("W")
        self._commit_raw("main", {b"run.sh": b"#!/bin/sh\necho a\necho m\n"},
                         chmod={"run.sh": "-x"})
        self._drive()
        said = self._dropped(["run.sh (issue_W)"])
        self.assertIn("the file mode set on run.sh (issue_W) would be lost or changed", said)
        self.assertNotIn("issue_X", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self._mode(t, "run.sh"), "100755")

    def test_xvi_b_the_mode_of_a_file_a_bundle_created_is_kept_too(self):
        # W adds an executable script; main merges W, then takes the bit off and adds a line.
        # W's lines are all still there; the mode it gave the file is not.
        w = self.h._finished("W", {"w.txt": "w\n"})
        self._commit_raw("fix/W", {b"new.sh": b"#!/bin/sh\necho w\n"}, chmod={"new.sh": "+x"})
        x = self.h._finished("X", {"xx.txt": "x\n"})
        old = self.h._earlier_fold([w, x], BATCH)
        self.h._merge("W")
        self._commit_raw("main", {b"new.sh": b"#!/bin/sh\necho w\necho m\n"},
                         chmod={"new.sh": "-x"})
        self._drive()
        said = self._dropped(["new.sh (issue_W)"])
        self.assertIn("the file mode set on new.sh (issue_W) would be lost or changed", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self._mode(t, "new.sh"), "100755")

    def test_xvi_c_the_bases_own_mode_change_of_a_bundles_file_keeps_the_refresh(self):
        # W adds a line to run.sh and leaves its mode; main makes it executable: main's own
        # change, never a reason to drop the refresh.
        self._main({"run.sh": "#!/bin/sh\necho a\n"})
        self._w_and_x_on_line({"run.sh": "#!/bin/sh\necho a\necho w\n"})
        self._commit_raw("main", chmod={"run.sh": "+x"})
        self._drive()
        t = self._kept()
        self.assertEqual(self._mode(t, "run.sh"), "100755")
        self.assertEqual(self.fx._show(t, "run.sh"), "#!/bin/sh\necho a\necho w\n")

    def test_xvi_d_a_deleted_file_loses_the_mode_a_bundle_set_as_well_as_its_lines(self):
        # W adds a line to run.sh and makes it executable; main merges W, then deletes run.sh
        # and adds another file. The file is gone, so its lines are, and so is the mode W gave
        # it: one clause for each.
        self._main({"run.sh": "#!/bin/sh\necho a\n"})
        w = self.h._finished("W", {"run.sh": "#!/bin/sh\necho a\necho w\n"})
        self._commit_raw("fix/W", chmod={"run.sh": "+x"})
        x = self.h._finished("X", {"xx.txt": "x\n"})
        old = self.h._earlier_fold([w, x], BATCH)
        self.h._merge("W")
        self._commit_raw("main", {b"run.sh": None, b"other.txt": b"o\n"})
        self._drive()
        said = self._dropped(["run.sh (issue_W)"])
        self.assertIn("the lines put in run.sh (issue_W) would be gone or changed", said)
        self.assertIn("the file mode set on run.sh (issue_W) would be lost or changed", said)
        self.assertNotIn("other.txt", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self._mode(t, "run.sh"), "100755")
        self.assertEqual(self.fx._show(t, "run.sh"), "#!/bin/sh\necho a\necho w\n")

    # -- (xvii) a bundle main was fast-forwarded to ------------------------------------------

    def test_xvii_a_fast_forwarded_bundles_reverted_line_beside_an_edit_drops_the_refresh(self):
        # W's commit is on main's first-parent chain, so it is not folded work by topology.
        # W's own first-parent commits down to its recorded cut point are, and name W.
        old = self._w_fast_forwarded()
        self._drive()
        said = self._dropped(["shared.txt (issue_W)", "would remove issue_W's work"])
        self.assertNotIn("issue_X", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "shared.txt"), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    def test_xvii_b_a_failed_git_step_reading_ws_cut_point_drops_with_that_cause(self):
        # (xvii)'s history; every `git merge-base --is-ancestor` the refresh runs on W's
        # recorded cut point fails (exit 128). That is a failed step, never a refused cut
        # point: the refresh is dropped with #893's failed-step cause, nothing is attributed,
        # and the line keeps W's line.
        old = self._w_fast_forwarded()
        cut = json.loads((self.cfg.bundle("W") / "publish.json").read_text(
            encoding="utf-8"))["cut_from"]
        hit: list[list[str]] = []

        def fail(stub, args, *a, **kw):
            if (isinstance(args, list) and args[3:5] == ["merge-base", "--is-ancestor"]
                    and args[5] == cut):
                hit.append(list(args))
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: injected")
            return stub(args, *a, **kw)

        with self._in_refresh(fail) as ran:
            self._drive()
        self.assertEqual(len(ran), 1)
        said = self.h._dropped("a git step failed (`git merge-base --is-ancestor` exited 128 "
                               "in ", "check that checkout, then re-run.")
        self.assertNotIn("would remove", said)
        self.assertTrue(hit, "W's recorded cut point was never read")
        self.assertIn("flow: carried issue_W, issue_X (finished in an earlier run)", self.h.err)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "shared.txt"), _edit(SHARED, {W_LINE: "w", X_LINE: "x"}))

    def test_xvii_c_a_refused_cut_point_adds_nothing_and_fails_nothing(self):
        # (xvii)'s history, but W's publish.json records no cut point (`cut_from`,
        # `host_ci_base`), W has no stack-base record and was not published stacked: refusal
        # 5 of `_member_cut_point`. W adds nothing of its own, its fast-forwarded commit is
        # the base's, and the refresh is kept: the documented limit, W's line not protected.
        old = self._w_fast_forwarded()
        d = self.cfg.bundle("W")
        record = json.loads((d / "publish.json").read_text(encoding="utf-8"))
        del record["cut_from"]
        self.assertEqual((record.get("host_ci_base"), record["mode"]), (None, "new-pr"))
        (d / "publish.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(publish.read_stack_base(d), "")
        self._drive()
        self.assertIn("flow: carried issue_W, issue_X (finished in an earlier run)", self.h.err)
        t = self._kept()
        self.assertTrue(self.fx._ancestor(old, t))
        self.assertEqual(self.fx._show(t, "shared.txt"),
                         _edit(SHARED, {W_LINE + 3: "m", X_LINE: "x"}))

    # -- (xviii) a bundle cut from a newer base than the line --------------------------------

    def _cut_from_a_newer_base(self) -> tuple[str, str]:
        """The line of [X, W, D] is cut from main at c0 with X on it; main then commits c1,
        adding `m1 = 1` to f.txt; W, published cut from main at c1, appends `w1 = 1`, and the
        run's next fold puts W on the line, c1 below it. Returns c1 and f.txt at c0."""
        f0 = "f0 = 0\nf1 = 1\nf2 = 2\n"
        self._main({"f.txt": f0})
        x = self.h._finished("X", {"xx.txt": "x\n"})
        tip = self.h._earlier_fold([x], XWD)
        c1 = self._main({"f.txt": "m1 = 1\n" + f0})
        w = self.h._finished("W", {"f.txt": "m1 = 1\n" + f0 + "w1 = 1\n"})
        self.assertEqual(json.loads((w / "publish.json").read_text(encoding="utf-8"))
                         ["cut_from"], c1)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            integrate.fold(self.cfg, [x, w], folded_this_run={sb.TARGET: tip}, batch=XWD)
        line = self.fx._tip(integrate.integration_branch(self.cfg, "main", XWD))
        self.assertTrue(self.fx._ancestor(tip, line))      # continued: still cut at c0
        self.assertTrue(self.fx._ancestor(c1, line))       # c1 came in under W's branch
        return c1, f0

    def test_xviii_a_base_edit_below_a_bundles_cut_point_keeps_the_refresh(self):
        _c1, f0 = self._cut_from_a_newer_base()
        self._main({"f.txt": "m1 = 2\n" + f0})             # an edit, not a revert
        self._drive("D", XWD)
        self.assertEqual(self.fx._show(self._kept(), "f.txt"), "m1 = 2\n" + f0 + "w1 = 1\n")

    def test_xviii_b_a_base_revert_below_a_bundles_cut_point_keeps_the_refresh(self):
        c1, f0 = self._cut_from_a_newer_base()
        self.fx._revert_on_main(c1)
        self._drive("D", XWD)
        self.assertEqual(self.fx._show(self._kept(), "f.txt"), f0 + "w1 = 1\n")

    # -- (xix) punctuation-only lines are not counted ------------------------------------------

    def test_xix_a_a_closing_line_a_bundle_removed_may_come_back(self):
        base = ("import a\n\n\ndef f():\n    one(\n        1,\n    )\n    two(\n        2,\n"
                "    )\n    return 0\n\n\ndef h():\n    return 1\n")
        mine = "\n\ndef g():\n    three(\n        3,\n    )\n"      # main's own call
        self._main({"blk.py": base})
        ws = base.replace("    two(\n        2,\n    )\n", "")
        self._w_and_x_on_line({"blk.py": ws})
        self._main({"blk.py": base + mine})
        self._drive()
        self.assertEqual(self.fx._show(self._kept(), "blk.py"), ws + mine)

    def _blk2(self) -> tuple[str, str]:
        """blk2.py on main: two calls, each ending in a line `    )`; and W's version of it,
        with a call of W's own ending so too."""
        base = ("def f():\n    one(\n        1,\n    )\n    return 0\n\n\ndef h():\n    two(\n"
                "        2,\n    )\n    return 1\n")
        return base, base.replace("    return 0\n", "    wcall(\n        9,\n    )\n"
                                                    "    return 0\n")

    def test_xix_b_a_closing_line_a_bundle_added_is_not_its_text(self):
        base, ws = self._blk2()
        self._main({"blk2.py": base})
        self._w_and_x_on_line({"blk2.py": ws})
        self._main({"blk2.py": base.replace("    two(\n        2,\n    )\n", "")})
        self._drive()
        self.assertEqual(self.fx._show(self._kept(), "blk2.py"),
                         ws.replace("    two(\n        2,\n    )\n", ""))

    def test_xix_c_a_reverted_call_is_still_counted_by_its_other_lines(self):
        base, ws = self._blk2()
        self._main({"blk2.py": base})
        old = self._w_and_x_on_line({"blk2.py": ws})
        self._merged_and_reverted("W")
        self._drive()
        said = self._dropped(["blk2.py (issue_W)", "would remove issue_W's work"])
        self.assertIn("the lines put in blk2.py (issue_W) would be gone or changed", said)
        t = self.h._built_on("D")
        self.assertEqual(t, old)
        self.assertEqual(self.fx._show(t, "blk2.py"), ws)

    # -- (xx) the documented position limit ----------------------------------------------------

    def test_xx_a_bundle_line_the_base_moves_within_its_file_counts_as_kept(self):
        # W adds `import os` as the first line; main merges W, reverts it, and appends its own
        # `import os` as the last line. The count per file is what is guaranteed, not where a
        # line sits: kept. A later issue that catches this changes this case.
        base = "import sys\n\n\ndef f():\n    return sys.argv\n"
        self._main({"mv.py": base})
        self._w_and_x_on_line({"mv.py": "import os\n" + base})
        self._merged_and_reverted("W")
        self._main({"mv.py": base + "import os\n"})
        self._drive()
        self.assertEqual(self.fx._show(self._kept(), "mv.py"), base + "import os\n")

    # -- (xxi) the refresh's git reads are bounded by what its merge changed --------------------

    def _reads_of_a_kept_refresh(self, files: int) -> list[tuple[list, int]]:
        """(v)'s history, W also adding ``files`` files ``w/f000.txt``…; main changes only
        another line of shared.txt, so the judgement reads one file of folded work. Returns
        each call the refresh made to ``subprocess.run`` (its argv) with the length of the
        output it captured."""
        self._main({"shared.txt": SHARED})
        w = self.h._finished("W", {"shared.txt": _edit(SHARED, {W_LINE: "w"})})
        self._commit_raw("fix/W", {f"w/f{i:03d}.txt".encode(): f"{i}\n".encode()
                                   for i in range(files)})
        x = self.h._finished("X", {"shared.txt": _edit(SHARED, {X_LINE: "x"})})
        self.h._earlier_fold([w, x], BATCH)
        self._main({"shared.txt": _edit(SHARED, {6: "m"})})
        calls: list[tuple[list, int]] = []

        def record(stub, args, *a, **kw):
            r = stub(args, *a, **kw)
            calls.append((list(args), len(getattr(r, "stdout", None) or b"")))
            return r

        with self._in_refresh(record) as ran:
            self._drive()
        self.assertEqual(len(ran), 1)
        self.assertEqual(self.fx._show(self._kept(), "shared.txt"),
                         _edit(SHARED, {W_LINE: "w", 6: "m", X_LINE: "x"}))
        self.assertTrue(calls)
        return calls

    def test_xxi_the_refresh_reads_no_more_for_more_files_it_does_not_judge(self):
        twenty = self._reads_of_a_kept_refresh(20)
        self._fixture()                            # run B: a history of its own
        two_hundred = self._reads_of_a_kept_refresh(200)
        named = re.compile(rb"w/f\d{3}\.txt")
        for argv, _size in [*twenty, *two_hundred]:
            for arg in argv:
                raw = arg if isinstance(arg, bytes) else str(arg).encode("utf-8",
                                                                         "surrogateescape")
                self.assertIsNone(named.search(raw), argv)
        grew = sum(n for _a, n in two_hundred) - sum(n for _a, n in twenty)
        self.assertLess(grew, 1024, "the refresh's reads grow with files it never judges")

    # -- (xxii) any error after the refresh's merge puts the line back first -------------------

    def test_xxii_an_error_after_the_refresh_merge_resets_the_line_and_propagates(self):
        # (v)'s history, the carry's fold driven directly (flow would catch the error further
        # up). The refresh's base merge runs; the next git call raises a UnicodeEncodeError
        # (iteration 10's LC_ALL=C failure), every later one runs.
        old = self._shared_on_line()
        self._main({"shared.txt": _edit(SHARED, {6: "m"})})
        self.h._planned("D", DWX)
        real, refresh = subprocess.run, integrate._refresh
        inside: list[int] = []
        merged: list[list] = []          # the refresh's base merge, once it ran
        hurt: list[list] = []            # the call the error was raised for
        raised: list[BaseException] = []

        def run(args, *a, **kw):
            if inside and merged and not hurt:
                hurt.append(list(args))
                raise UnicodeEncodeError("ascii", "x", 0, 1, "injected")
            r = real(args, *a, **kw)
            if (inside and not merged and isinstance(args, list)
                    and args[3:5] == ["merge", "--no-ff"]):
                merged.append(list(args))
            return r

        def judged(*a, **kw):
            inside.append(1)
            try:
                return refresh(*a, **kw)
            except BaseException as exc:
                raised.append(exc)
                raise
            finally:
                inside.pop()

        bundles = [self.cfg.bundle("W"), self.cfg.bundle("X")]
        with mock.patch.object(integrate, "_refresh", side_effect=judged), \
                mock.patch.object(integrate.subprocess, "run", run), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                self.assertRaises(UnicodeEncodeError):
            integrate.fold(self.cfg, bundles, folded_this_run={sb.TARGET: old}, batch=BATCH,
                           refresh=set())
        self.assertEqual((len(merged), len(hurt)), (1, 1))
        self.assertEqual([type(e) for e in raised], [UnicodeEncodeError])
        wt = integrate._integ_worktree(self.fx.primary, "main")
        self.assertEqual(_gitb(wt, "rev-parse", "HEAD").decode().strip(), old)
        self.assertNotEqual(subprocess.run(["git", "-C", str(wt), "rev-parse", "-q", "--verify",
                                            "MERGE_HEAD"], capture_output=True).returncode, 0)
        self.assertEqual(self.fx._tip(integrate.integration_branch(self.cfg, "main", BATCH)),
                         old)


if __name__ == "__main__":
    unittest.main()
