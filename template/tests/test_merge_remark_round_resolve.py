"""A published remark round is replied on, resolved and merged, and the wave goes on (#923).

#922 left a published round stopped with "replying to and resolving its threads and merging
are not available yet — do them at the PR". Now the merge step answers the threads the
round's reply plan marked addressed: one reply naming the round commit, then a resolve, each
recorded in ``remark-round.json``; the rest are recorded ``declined``. It merges the PR and
ends the round only once the host shows it merged into the bundle's target base at a head
holding the round's work, and the wave goes on in the same run. A re-run finishes what an
earlier one left, from the host's own report and the records the round's publish wrote (the
per-round ``patch.diff`` hash among them).

Real git: the ``StackFoldGit`` fixture of tests/test_integrate_stack_bases.py (a bare
``origin``, a primary checkout, a ``human`` clone), loaded by path as
tests/test_merge_remark_round_publish.py loads it. The runs go through ``flow.flow_ids`` with
the real driver, worktrees, publish (the first one and the round's) and merge step; the
reply-step legs call ``merge.merge_wave`` on a world one such run left. The builder,
reviewer, sign-off and publisher leaves are stubbed; the publisher is not in stub mode (that
makes every merge a dry run). ``gh`` is a stub host in front of ``subprocess.run``: it keeps
each PR's state, head and base, its review threads with every comment (a thread's read names
the PR it is on), both GraphQL mutations, the rollup and ``gh pr merge``, which merges on the
fixture's origin from the ``human`` clone (or queues, squashes, takes the already-merged path,
or merges into another base), pushing ``refs/pull/<n>/head`` for a merged PR from that clone.
As a real host does, it refuses a ``--match-head-commit`` that is not the head it reports (its
already-merged path applies none). ``viewer { login __typename }`` answers the account our
replies are posted as. A test can make a thread's read answer NOT_FOUND while the PR still
lists it, or name another PR URL ("" included) as the thread's, the PR's thread list or ``gh pr
view`` fail, or run a step at the PR's next ``gh pr ready``. PR URLs are
``https://example.test/pull/<n>``.

The stub host's merge rule, one per test. ``"bot-review"`` (the default): ``gh pr merge``
fails BLOCKED while the stub bot's CHANGES_REQUESTED review stands on the PR (in
``latestReviews`` and ``latestOpinionatedReviews``); the bot lifts it once the PR's head
holds a round commit (the stub sees the round's push), and unresolved threads alone do not
block. ``"conversations"``: it fails BLOCKED while any thread of the PR is unresolved.

The batch: P (50) and S (55) in wave 0, Q (60, ``Depends on: P``) in wave 1. P is blocked by
review-bot threads T1 (``a.py:12``) and T2 (``b.py:3``). The round's builder answers T1
addressed (its delta touches ``a.py``) and T2 not.

The re-run legs start from a world a first run leaves whose reply step stopped at its first
read of the host (the `gh` account could not be read, so nothing was posted), then set the
records by hand (the round's patch hash, a thread's status), so with the production change
reverted their red lands on the re-run itself. Leg (n)'s no-change re-runs take the round's
hash from the publisher's own write instead, so they go red without that write. Only modules
are imported (never a symbol the change adds), so with the production change reverted these
cases still load and run, and fail on their assertions.
    cd template && PYTHONPATH=src python3 -m unittest tests.test_merge_remark_round_resolve
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import (cleanup, cli, config, flow, leaves, merge, publish, remark_round,
                          revert, signoff, state, worktree)

_SPEC = importlib.util.spec_from_file_location(
    "stack_bases_fixture", Path(__file__).with_name("test_integrate_stack_bases.py"))
sb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sb)

TODAY = "2026-11-25"
P, S, Q = "50", "55", "60"
ROUND = "remark-round.json"
RESPONSES = "remark-responses.json"
HASHES = "patch_sha256"            # the round record's per-round patch.diff hash (#923, E)
BOTS = ["lint-bot", "codex-bot"]
BOT = "lint-bot"                   # the review bot whose change request blocks a merge
VIEWER = ("pdca-operator", "User")     # the `gh` account our replies are posted as
SHA = r"^[0-9a-f]{40}$"
MERGE_ERROR = ("GraphQL: Pull request is not mergeable: the base branch policy prohibits the "
               "merge. (mergePullRequest)")
A = "".join(f"a line {i}\n" for i in range(1, 21))
B = "".join(f"b line {i}\n" for i in range(1, 11))
C = "".join(f"c line {i}\n" for i in range(1, 11))
E = "".join(f"e line {i}\n" for i in range(1, 11))


def _url(iid: str) -> str:
    return f"https://example.test/pull/{iid}"


PR = _url(P)
BRANCH = f"fix/{P}"


def _thread(tid: str, path: str, line: int, who: str = "lint-bot", kind: str = "Bot") -> dict:
    """One review thread as the stub host keeps it: its first comment is the remark."""
    return {"id": tid, "path": path, "line": line, "outdated": False, "resolved": False,
            "gone": False,
            "comments": [{"body": f"{path}:{line} needs another look",
                          "author": {"__typename": kind, "login": who}}]}


def _edit(text: str, lines: dict[int, str]) -> str:
    out = text.splitlines(keepends=True)
    for n, new in lines.items():
        out[n - 1] = new + "\n"
    return "".join(out)


def _fields(args: list[str]) -> dict[str, str]:
    """The ``-f name=value`` fields of a ``gh api graphql`` call."""
    out = {}
    for i, x in enumerate(args):
        if x == "-f" and i + 1 < len(args):
            k, _, v = args[i + 1].partition("=")
            out[k] = v
    return out


class RoundResolve(unittest.TestCase):

    def setUp(self) -> None:
        self._real_run = subprocess.run

    # -- the world ---------------------------------------------------------------------------

    def _fresh(self, *, rounds: int = 1, p_threads=None, s_threads=(), rule: str = "bot-review",
               q_extra: str = "") -> None:
        """A new world: origin and the operator's checkout with the base files, the config of
        the criterion, the stub host and the leaves' plans, and the three briefs."""
        self.fx = sb.StackFoldGit()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        cfg = self.cfg = self.fx.cfg
        cfg.publisher = dataclasses.replace(cfg.publisher, mode="command")
        cfg.wave_mode = "merge"
        cfg.merge_requires = "all"
        cfg.merge_wait_secs = 0
        cfg.max_passes = 3
        cfg.remark_rounds = rounds
        cfg.review_bots = list(BOTS)
        cfg.fix_branch_pattern = "fix/{id}"
        for name, text in {"a.py": A, "b.py": B, "c.py": C, "e.py": E}.items():
            (self.fx.primary / name).write_text(text, encoding="utf-8")
        sb._git(self.fx.primary, "add", "--all")
        sb._git(self.fx.primary, "commit", "-q", "-m", "base files")
        sb._git(self.fx.primary, "push", "-q", "origin", "main")
        self.owner = self.fx.origin.parent.name
        # The host.
        self.rule = rule
        self.threads: dict[str, list[dict]] = {
            P: list(p_threads) if p_threads is not None else [
                _thread("T1", "a.py", 12), _thread("T2", "b.py", 3, "codex-bot")],
            S: list(s_threads), Q: []}
        # The stub bot's change request stands on P (and on S when S has threads).
        self.cr: dict[str, bool] = {P: True, S: bool(s_threads)}
        self.state_of: dict[str, str] = {}         # id → OPEN (default) / MERGED / CLOSED
        self.merged_at: dict[str, str] = {}        # id → the head its PR merged with
        self.merged_base: dict[str, str] = {}      # id → the base it merged into
        self.head_override: dict[str, str] = {}    # id → the head an OPEN PR reports
        self.late: dict[str, int] = {}             # id → reads that still say OPEN once merged
        self.plan: dict[tuple[str, int], object] = {}    # (id, nth merge) → what it does
        self.before_merge: dict[tuple[str, int], object] = {}
        self.merge_count: dict[str, int] = {}
        self.at_merge: dict[tuple[str, int], dict[str, bool]] = {}   # threads' resolved, then
        self.rollup: dict[str, str] = {}
        self.pull_refs = True                      # push refs/pull/<n>/head on a merge
        self.viewer = VIEWER
        self.reply_as: tuple[str, str] | None = None     # who the host says our reply is by
        self.viewer_fails = False
        self.page_fault: set[str] = set()          # threads whose comments cannot be paged
        self.not_found: set[str] = set()           # threads whose read says NOT_FOUND, listed
        self.thread_pr: dict[str, str] = {}        # thread → the PR URL its read names
        self.list_fails = False                    # the PR's thread list cannot be read
        # The PR's thread list answered with exit 0 but not whole: "errors" (GraphQL errors, the
        # NOT_FOUND threads left out), "no-page-info" (no `hasNextPage`, those threads left
        # out) or "no-id" (those threads listed with no id).
        self.list_shape = ""
        self.view_faults: dict[str, int] = {}      # id → this many next `gh pr view`s fail
        self.on_ready: dict[str, object] = {}      # id → run at its next `gh pr ready`
        self.reply_fault = ""                      # "" | "errors": GraphQL errors, exit 0
        self.resolve_faults = 0                    # this many resolves fail
        self.calls: list[list[str]] = []
        # The leaves.
        self.first_edits = {P: {"a.py": {12: "a line 12 - first fix"},
                                "b.py": {3: "b line 3 - first fix"}},
                            S: {"c.py": {2: "c line 2 - S"}},
                            Q: {"e.py": {4: "e line 4 - Q"}}}
        self.round_edits: dict[tuple[str, int], dict] = {
            (P, 1): {"a.py": {12: "a line 12 - round fix"}},
            (P, 2): {"a.py": {14: "a line 14 - round 2 fix"}},
            (S, 1): {"c.py": {2: "c line 2 - S, round fix"}}}
        self.answers = {
            "T1": {"addressed": True, "reply": "Fixed: a.py:12 now stops at the end."},
            "T2": {"addressed": False, "reply": "Kept: b.py:3 keeps the new default."},
            "T3": {"addressed": True, "reply": "Fixed: a.py:14 now checks the bound."},
            "T4": {"addressed": True, "reply": "Fixed: c.py:2 now trims the name."}}
        self.review_rows: list[str] = []
        self.decisions: dict[str, list[str | None]] = {}
        self.builds: list[dict] = []
        sb._brief(cfg.bundle(P))
        sb._brief(cfg.bundle(S))
        sb._brief(cfg.bundle(Q), extra=f"- **Depends on:** {P}\n{q_extra}")

    # -- the stub host ---------------------------------------------------------------------

    def _sub(self, args, *a, **kw):
        """`gh` answered as the host, `git` run for real; both recorded. A round's push onto
        a PR branch is the round commit the stub bot re-reviews: its change request is lifted."""
        if not (isinstance(args, list) and args[:1] in (["gh"], ["git"])):
            return self._real_run(args, *a, **kw)
        self.calls.append([str(x) for x in args])
        if args[0] == "git":
            r = self._real_run(args, *a, **kw)
            pushed = [x for x in args if str(x).startswith("HEAD:refs/heads/fix/")]
            if "push" in args and pushed and r.returncode == 0:
                self.cr[str(pushed[0]).rsplit("/", 1)[-1]] = False
            return r
        return self._gh([str(x) for x in args])

    def _state(self, iid: str) -> str:
        st = self.state_of.get(iid, "OPEN")
        if st == "MERGED" and self.late.get(iid):
            self.late[iid] -= 1
            return "OPEN"
        return st

    def _head(self, iid: str) -> str:
        if self.state_of.get(iid) == "MERGED":
            return self.merged_at[iid]
        if iid in self.head_override:
            return self.head_override[iid]
        branch = f"fix/{iid}"
        return self.fx._tip(branch) if self.fx._has(branch) else ""

    def _blocked(self, iid: str) -> bool:
        if self.rule == "conversations":
            return any(not t["resolved"] and not t["gone"] for t in self.threads.get(iid, []))
        return bool(self.cr.get(iid))

    def _thread_of(self, tid: str) -> dict | None:
        return next((t for ts in self.threads.values() for t in ts if t["id"] == tid), None)

    def _gh(self, args: list[str]) -> subprocess.CompletedProcess:
        def ok(out=""):
            return subprocess.CompletedProcess(args, 0, out, "")

        def no(err, out=""):
            return subprocess.CompletedProcess(args, 1, out, err)

        if args[1:3] == ["api", "graphql"]:
            return self._graphql(args, ok, no)
        if args[1] == "issue":                       # the tracker: every issue is open
            fields = args[args.index("--json") + 1] if "--json" in args else ""
            return ok(json.dumps({"comments": []} if fields == "comments" else
                                 {"state": "OPEN", "stateReason": "", "closedAt": ""}))
        if args[1] == "repo":
            return ok("{}")
        verb = args[2]
        if verb == "list":
            head = args[args.index("--head") + 1]
            iid = head.removeprefix("fix/")
            listed = self.fx._has(head) and self.state_of.get(iid, "OPEN") == "OPEN"
            return ok(json.dumps([{"url": _url(iid), "number": int(iid), "headRefName": head,
                                   "headRepositoryOwner": {"login": self.owner}}]
                                 if listed else []))
        if verb == "create":
            head = args[args.index("--head") + 1].split(":", 1)[-1]
            return ok(_url(head.removeprefix("fix/")) + "\n")
        iid = args[3].rsplit("/", 1)[-1]
        if verb == "view" and self.view_faults.get(iid):
            self.view_faults[iid] -= 1
            return no("HTTP 502: Bad Gateway")
        if verb == "view":
            st = self._state(iid)
            cr = bool(self.cr.get(iid)) and st == "OPEN"
            return ok(json.dumps({
                "state": st, "headRefOid": self._head(iid),
                "baseRefName": self.merged_base.get(iid, "main"),
                "mergeStateStatus": "BLOCKED" if st == "OPEN" and self._blocked(iid) else "CLEAN",
                "reviewDecision": "CHANGES_REQUESTED" if cr else "",
                "latestReviews": ([{"state": "CHANGES_REQUESTED", "author": {"login": BOT}}]
                                  if cr else [])}))
        if verb == "checks":
            bucket = self.rollup.get(iid, "pass")
            return subprocess.CompletedProcess(args, 0 if bucket == "pass" else 1,
                                               json.dumps([{"name": "ci", "bucket": bucket}]), "")
        if verb == "update-branch":                  # GitHub merges the base into the PR
            self.fx._update_branch(iid)
            return ok()
        if verb == "merge":
            return self._merge(iid, ok, no, args)
        if verb == "ready" and "--undo" not in args and iid in self.on_ready:
            self.on_ready.pop(iid)()
        return ok()                                   # ready, ready --undo, edit

    def _merge(self, iid: str, ok, no, args: list[str]) -> subprocess.CompletedProcess:
        n = self.merge_count[iid] = self.merge_count.get(iid, 0) + 1
        self.at_merge[(iid, n)] = {t["id"]: t["resolved"] for t in self.threads.get(iid, [])}
        hook = self.before_merge.pop((iid, n), None)
        if hook:
            hook()
        action = self.plan.pop((iid, n), None)
        action = action() if callable(action) else action
        if action is None:
            action = "block" if self._blocked(iid) else "merge"
        if action.startswith("already:"):             # gh's already-merged path: exit 0, and
            head = action.split(":", 1)[1]            # `--match-head-commit` is not applied
            self._push_pull_ref(iid, head)
            self.state_of[iid], self.merged_at[iid] = "MERGED", head
            return ok()
        pin = self._pin(args)
        if pin and pin != self._head(iid):            # the host merges only the head pinned
            return no("GraphQL: Head branch was modified. Review and try the merge again. "
                      "(mergePullRequest)")
        if action == "block":
            return no(MERGE_ERROR)
        if action == "queue":                         # a merge queue takes it: still OPEN
            return ok()
        if action.startswith("other-base:"):          # merged into another branch
            head = self._head(iid)
            self._push_pull_ref(iid, head)
            self.state_of[iid], self.merged_at[iid] = "MERGED", head
            self.merged_base[iid] = action.split(":", 1)[1]
            return ok()
        self._land(iid, squash=action == "squash")
        if action == "late":                          # the next read still says OPEN
            self.late[iid] = 1
        return ok()

    def _land(self, iid: str, *, squash: bool = False) -> None:
        """The host merges ``fix/<iid>`` into main (a merge commit, or a squash that then
        deletes the branch), keeping ``refs/pull/<n>/head`` at the PR's head."""
        h = self.fx.human
        sb._git(h, "fetch", "-q", "origin")
        head = sb._git(h, "rev-parse", f"origin/fix/{iid}").strip()
        sb._git(h, "checkout", "-q", "-B", "main", "origin/main")
        if squash:
            sb._git(h, "merge", "-q", "--squash", f"origin/fix/{iid}")
            sb._git(h, "commit", "-q", "-m", f"squash fix/{iid}")
        else:
            sb._git(h, "merge", "-q", "--no-ff", "--no-edit", f"origin/fix/{iid}")
        sb._git(h, "push", "-q", "origin", "main")
        self._push_pull_ref(iid, head)
        if squash:
            self.fx._delete(f"fix/{iid}")
        self.state_of[iid], self.merged_at[iid] = "MERGED", head

    def _push_pull_ref(self, iid: str, head: str) -> None:
        if self.pull_refs:
            sb._git(self.fx.human, "fetch", "-q", "origin")
            sb._git(self.fx.human, "push", "-q", "--force", "origin",
                    f"{head}:refs/pull/{iid}/head")

    def _graphql(self, args: list[str], ok, no) -> subprocess.CompletedProcess:
        f = _fields(args)
        query = f.get("query", "")
        if "addPullRequestReviewThreadReply" in query:
            if self.reply_fault == "errors":
                return ok(json.dumps({"errors": [{"message": "stub: the reply was refused"}]}))
            t = self._thread_of(f["thread"])
            login, kind = self.reply_as or self.viewer
            t["comments"].append({"body": f["body"],
                                  "author": {"__typename": kind, "login": login}})
            return ok(json.dumps({"data": {"addPullRequestReviewThreadReply": {
                "comment": {"id": f"C-{t['id']}-{len(t['comments'])}"}}}}))
        if "resolveReviewThread" in query:
            if self.resolve_faults:
                self.resolve_faults -= 1
                return no("gh: stub: the resolve was refused",
                          json.dumps({"errors": [{"message": "stub: the resolve was refused"}]}))
            t = self._thread_of(f["thread"])
            t["resolved"] = True
            return ok(json.dumps({"data": {"resolveReviewThread": {
                "thread": {"id": t["id"], "isResolved": True}}}}))
        if "viewer" in query:
            if self.viewer_fails:
                return no("HTTP 401: Bad credentials")
            login, kind = self.viewer
            return ok(json.dumps({"data": {"viewer": {"login": login, "__typename": kind}}}))
        if "node(id:" in query:                       # one thread's comments, by its id
            t = self._thread_of(f["id"])
            if t is None or t["gone"] or f["id"] in self.not_found:
                return no("gh: Could not resolve to a node", json.dumps({
                    "data": {"node": None},
                    "errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a node"}]}))
            more = f["id"] in self.page_fault         # a next page, with no cursor to ask by
            on = next(i for i, ts in self.threads.items() if t in ts)    # the PR it is on
            return ok(json.dumps({"data": {"node": {
                "isResolved": t["resolved"],
                "pullRequest": {"url": self.thread_pr.get(t["id"], _url(on))},
                "comments": {"pageInfo": {"hasNextPage": more, "endCursor": None},
                             "nodes": t["comments"][:1] if more else t["comments"]}}}}))
        iid = f.get("url", "").rsplit("/", 1)[-1]
        if "latestOpinionatedReviews" in query:
            nodes = ([{"state": "CHANGES_REQUESTED",
                       "author": {"__typename": "Bot", "login": BOT}}] if self.cr.get(iid) else [])
            return ok(json.dumps({"data": {"resource": {"latestOpinionatedReviews": {
                "pageInfo": {"hasNextPage": False}, "nodes": nodes}}}}))
        if self.list_fails:                           # the PR's threads, by its URL
            return no("HTTP 502: Bad Gateway")
        nodes = []
        for t in self.threads.get(iid, []):
            hidden = t["id"] in self.not_found
            if t["gone"] or (hidden and self.list_shape in ("errors", "no-page-info")):
                continue
            first = t["comments"][0]
            nodes.append({"id": t["id"], "isResolved": t["resolved"], "isOutdated": t["outdated"],
                          "path": t["path"], "line": t["line"], "originalLine": t["line"],
                          "comments": {"nodes": [{
                              "body": first["body"], "url": f"{_url(iid)}#{t['id']}",
                              "authorAssociation": "NONE", "author": first["author"]}]}})
            if hidden and self.list_shape == "no-id":
                del nodes[-1]["id"]
        page = ({} if self.list_shape == "no-page-info"
                else {"hasNextPage": False, "endCursor": None})
        answer = {"data": {"resource": {"reviewThreads": {"pageInfo": page, "nodes": nodes}}}}
        if self.list_shape == "errors":
            answer["errors"] = [{"type": "FORBIDDEN", "path": ["resource", "reviewThreads"],
                                 "message": "stub: some threads could not be read"}]
        return ok(json.dumps(answer))

    # -- the leaves ------------------------------------------------------------------------

    def _build(self, d: Path, cfg) -> None:
        """Do: edit the real worktree (a first cycle on the base, a round on the PR head)
        and write its diff; a round also answers each thread of its round."""
        iid = d.name.removeprefix("issue_")
        rec = remark_round.read(d)
        n = rec.get("rounds") if rec else 0
        wt = worktree.ensure(d, cfg)
        self.assertIsNotNone(wt)
        self.builds.append({"bundle": d.name, "round": n,
                            "head": sb._git(wt, "rev-parse", "HEAD").strip()})
        edits = self.round_edits.get((iid, n), {}) if rec else self.first_edits[iid]
        for name, lines in edits.items():
            (wt / name).write_text(_edit((wt / name).read_text(encoding="utf-8"), lines),
                                   encoding="utf-8")
        sb._git(wt, "add", "--all")
        (d / "patch.diff").write_text(sb._git(wt, "diff", "--cached", "HEAD"), encoding="utf-8")
        (d / "build-notes.md").write_text("test builder\n", encoding="utf-8")
        if rec:
            mine = [tid for tid, e in (rec.get("threads") or {}).items() if e.get("round") == n]
            (d / RESPONSES).write_text(json.dumps({t: self.answers[t] for t in mine}),
                                       encoding="utf-8")

    def _review(self, d: Path, cfg) -> None:
        """The stub reviewer; in a round, with the §6 rows a test adds."""
        leaves._stub_review(d, cfg)
        if not self.review_rows or not (d / ROUND).exists():
            return
        lines = (d / "check-review.md").read_text(encoding="utf-8").rstrip().splitlines()
        extra = [f"- NEEDS-HUMAN — {r}" for r in self.review_rows]
        (d / "check-review.md").write_text("\n".join(lines[:-1] + ["", *extra, "", lines[-1]])
                                           + "\n", encoding="utf-8")

    def _signoff(self, cfg, bundles: list[Path]) -> None:
        """Each bundle's next queued decision (accept by default; None decides nothing)."""
        for d in bundles:
            queue = self.decisions.get(d.name.removeprefix("issue_"))
            decision = queue.pop(0) if queue else "accept"
            if decision is None:
                continue
            summary = d / "SUMMARY.md"
            summary.write_text(summary.read_text(encoding="utf-8").replace("- [ ]", "- [x]"),
                               encoding="utf-8")
            (d / leaves.SIGNOFF_DECISION).write_text(decision + "\n", encoding="utf-8")

    def _draft(self, d: Path, cfg) -> None:
        """The publisher leaf: the two texts."""
        iid = d.name.removeprefix("issue_")
        msg = (f"Fix the thing{' (remark round)' if remark_round.live(d) else ''}\n\n"
               f"Fixes #{iid}\n")
        (d / publish.COMMIT_MSG).write_text(msg, encoding="utf-8")
        (d / publish.PR_BODY).write_text(f"**User impact:** {msg}", encoding="utf-8")

    def _stubs(self, stack: ExitStack) -> None:
        stack.enter_context(mock.patch.object(subprocess, "run", self._sub))
        stack.enter_context(mock.patch.object(leaves, "do_build", self._build))
        stack.enter_context(mock.patch.object(leaves, "run_review", self._review))
        stack.enter_context(mock.patch.object(leaves, "run_signoff_batch", self._signoff))
        stack.enter_context(mock.patch.object(leaves, "run_publish", self._draft))
        stack.enter_context(mock.patch.object(merge, "_sleep", lambda _s: None))

    # -- running ---------------------------------------------------------------------------

    def _run(self, ids=(P, S, Q), *, patches=()) -> None:
        """One ``flow.flow_ids`` run of ``ids``: its results, holds, exit code and stderr."""
        self.mark = len(self.calls)
        self.builds_before = len(self.builds)
        err = io.StringIO()
        self.holds: dict[str, str] = {}
        try:
            with ExitStack() as stack:
                self._stubs(stack)
                for p in patches:
                    stack.enter_context(p)
                stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(redirect_stderr(err))
                self.results = flow.flow_ids(self.cfg, list(ids), do_publish=True,
                                             do_act=False, by="T", today=TODAY,
                                             holds=self.holds)
        finally:
            self.err = err.getvalue()
        self.rc = cli._results_rc(self.results, holds=self.holds)
        self.assertNotIn("Traceback", self.err)

    def _merge_wave(self, *ids: str, dry: bool = False, patches=()) -> int:
        """``merge.merge_wave`` over ``ids`` on this world; its stdout and stderr kept."""
        self.mark = len(self.calls)
        err, out = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            rc = merge.merge_wave(self.cfg, [self.cfg.bundle(i) for i in ids], dry_run=dry,
                                  method="merge")
        self.err, self.out = err.getvalue(), out.getvalue()
        self.assertNotIn("Traceback", self.err)
        return rc

    def _publish(self, iid: str) -> int:
        """``publish.publish`` of ``iid`` on this world, as the flow calls it; stderr kept."""
        err = io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(err))
            rc = publish.publish(self.cfg, iid, by="T", today=TODAY)
        self.err = err.getvalue()
        self.assertNotIn("Traceback", self.err)
        return rc

    def _cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(mock.patch.object(config.Config, "load",
                                                  lambda *_a, **_k: self.cfg))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(out))
            rc = cli.main(list(argv))
        return rc, out.getvalue()

    def _published(self, **kw) -> str:
        """A world where P's round 1 is accepted and pushed by a run whose reply step stopped
        at its first read (the host could not say who `gh` is): nothing posted, P not merged,
        S never attempted, Q not built. Then the round's patch hash in its record, as its
        publish writes it. Returns the round commit."""
        self._fresh(**kw)
        self.viewer_fails = True
        self._run()
        self.viewer_fails = False
        sha = (self._rec().get("pushed") or {}).get("1", "")
        self.assertRegex(sha, SHA, self.err)
        self.assertEqual(self.fx._tip(BRANCH), sha)
        self.assertEqual(self._statuses(), {t["id"]: "open" for t in self.threads[P]}, self.err)
        self.assertEqual(self._mutations(), [])
        self.assertEqual(len(self._merges(P)), 1, self.err)
        self._seed_hash()
        return sha

    def _no_change(self) -> None:
        """A world where P's round 1 changed nothing (T1 and T2 answered not addressed): the
        round accepted and published as ``no-change`` by the publisher, which recorded the hash
        of the empty patch.diff it read, and its merge blocked again by the bot's review (no
        commit was pushed for the bot to re-review): P not merged, its round not ended."""
        self._fresh()
        self.round_edits = {}
        for tid in ("T1", "T2"):
            self.answers[tid] = {"addressed": False, "reply": f"Kept as it is ({tid})."}
        self._run()
        rec = self._rec()
        self.assertEqual(rec["pushed"], {"1": "no-change"}, self.err)
        self.assertEqual(rec.get(HASHES), {"1": hashlib.sha256(b"").hexdigest()}, self.err)
        self.assertEqual(self.state_of.get(P, "OPEN"), "OPEN")
        self._not_ended()

    def _seed_hash(self, iid: str = P) -> None:
        """The sha256 of ``iid``'s patch.diff as its round's publish read it, in its record."""
        digest = hashlib.sha256((self.cfg.bundle(iid) / "patch.diff").read_bytes()).hexdigest()
        self._edit_rec(lambda r: r.update({HASHES: {**(r.get(HASHES) or {}),
                                                    str(r["rounds"]): digest}}), iid)

    def _seed_replied(self, sha: str, *, on_host: bool = True, by=None) -> None:
        """As after a run whose resolve of T1 failed: T1 recorded ``replied:<sha>`` and, when
        ``on_host``, our reply on it at the host (by ``by``, the viewer by default)."""
        self._edit_rec(lambda r: r["threads"]["T1"].update(status=f"replied:{sha}"))
        if on_host:
            login, kind = by or self.viewer
            self._thread_of("T1")["comments"].append({
                "body": f"{self.answers['T1']['reply']} (addressed in {sha})",
                "author": {"__typename": kind, "login": login}})

    # -- reading ---------------------------------------------------------------------------

    def _rec(self, iid: str = P) -> dict:
        return json.loads((self.cfg.bundle(iid) / ROUND).read_text(encoding="utf-8"))

    def _pub(self, iid: str) -> dict:
        return json.loads((self.cfg.bundle(iid) / "publish.json").read_text(encoding="utf-8"))

    def _statuses(self, iid: str = P) -> dict[str, str]:
        return {t: e.get("status") for t, e in self._rec(iid)["threads"].items()}

    def _edit_rec(self, change, iid: str = P) -> None:
        rec = self._rec(iid)
        change(rec)
        (self.cfg.bundle(iid) / ROUND).write_text(json.dumps(rec, indent=2), encoding="utf-8")

    def _edit_pub(self, change, iid: str = P) -> None:
        rec = self._pub(iid)
        change(rec)
        (self.cfg.bundle(iid) / "publish.json").write_text(json.dumps(rec, indent=2),
                                                           encoding="utf-8")

    def _posted(self, mutation: str, since: int = 0) -> list[tuple[str | None, str | None]]:
        """Each `gh api graphql` call of ``mutation`` since call ``since``: (thread, body)."""
        return [(f.get("thread"), f.get("body")) for c in self.calls[since:]
                if c[:3] == ["gh", "api", "graphql"]
                for f in [_fields(c)] if mutation in f.get("query", "")]

    def _mutations(self, since: int = 0) -> list[list[str]]:
        return [c for c in self.calls[since:] if c[:3] == ["gh", "api", "graphql"]
                and "mutation" in _fields(c).get("query", "")]

    def _pr_calls(self, verb: str, iid: str, since: int = 0) -> list[list[str]]:
        return [c for c in self.calls[since:] if c[:3] == ["gh", "pr", verb]
                and len(c) > 3 and c[3] == _url(iid)]

    def _merges(self, iid: str, since: int = 0) -> list[list[str]]:
        return self._pr_calls("merge", iid, since)

    def _undos(self, iid: str, since: int = 0) -> list[list[str]]:
        return [c for c in self._pr_calls("ready", iid, since) if "--undo" in c]

    @staticmethod
    def _pin(call: list[str]) -> str:
        return call[call.index("--match-head-commit") + 1] if "--match-head-commit" in call else ""

    def _round_push(self, nth: int = 0) -> int:
        """The index in ``calls`` of P's ``nth`` round push."""
        at = [i for i, c in enumerate(self.calls) if c[:1] == ["git"] and "push" in c
              and f"HEAD:refs/heads/{BRANCH}" in c]
        self.assertGreater(len(at), nth, self.err)
        return at[nth]

    def _lines(self, *parts: str) -> list[str]:
        return [x for x in self.err.splitlines() if all(p in x for p in parts)]

    def _refused(self, *parts: str) -> str:
        """The one refusal of P's round by its merge step, holding ``parts``."""
        line = self._lines(f"!!! merge: issue_{P} ({PR}) was NOT merged — remark round 1", *parts)
        self.assertEqual(len(line), 1, self.err)
        return line[0]

    def _built(self, iid: str, since: int | None = None) -> bool:
        start = self.builds_before if since is None else since
        return any(b["bundle"] == f"issue_{iid}" for b in self.builds[start:])

    def _q_not_built(self) -> None:
        self.assertFalse(self._built(Q), self.err)
        self.assertNotEqual(self.results.get(Q), state.COMPLETE)

    def _ended(self, iid: str = P) -> dict:
        rec = self._rec(iid)
        end = rec.get("ended")
        self.assertIsInstance(end, dict, self.err)
        self.assertEqual(end.get("round"), rec["rounds"])
        self.assertRegex(end.get("head") or "", SHA)
        self.assertEqual(end.get("base"), "main")
        return end

    def _not_ended(self, iid: str = P) -> None:
        self.assertNotIn("ended", self._rec(iid), self.err)

    # -- the criterion -----------------------------------------------------------------------

    def test_criterion_the_round_is_replied_resolved_and_merged_and_the_wave_goes_on(self):
        self._fresh()
        self._run()
        d = self.cfg.bundle(P)
        sha = (self._rec().get("pushed") or {}).get("1", "")
        self.assertRegex(sha, SHA, self.err)
        pushed_at = self._round_push()

        # (1) one reply for T1 naming the full round commit, one resolve, none for T2; the
        # record: T1 resolved, T2 declined, and an `ended` entry naming the target base.
        self.assertEqual(self._posted("addPullRequestReviewThreadReply"),
                         [("T1", f"{self.answers['T1']['reply']} (addressed in {sha})")],
                         self.err)
        self.assertEqual([t for t, _b in self._posted("resolveReviewThread")], ["T1"])
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"})
        end = self._ended()
        self.assertEqual(end["head"], self.merged_at[P])
        self.assertTrue(self.fx._ancestor(sha, end["head"]))

        # (2) `gh pr merge` exactly twice for P: on the pre-round head, refused BLOCKED, which
        # opened the round; then after the round's publish, pinned to a head holding the round
        # commit, which merged with T2 still unresolved. S merges, Q builds, one run, exit 0.
        merges = self._merges(P)
        self.assertEqual(len(merges), 2, self.err)
        self.assertEqual(self._pin(merges[0]), self._rec()["pinned_head"])
        self.assertLess(self.calls.index(merges[0]), pushed_at)
        self.assertEqual(self._merges(P, since=pushed_at), [merges[1]])
        self.assertTrue(self.fx._ancestor(sha, self._pin(merges[1])))
        self.assertEqual(self.at_merge[(P, 2)], {"T1": True, "T2": False})
        self.assertEqual(self.state_of.get(P), "MERGED")
        self.assertEqual(len(self._merges(S)), 1, self.err)
        self.assertEqual(self.state_of.get(S), "MERGED")
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.results.get(Q), state.COMPLETE)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.rc, 0, self.err)

        # (3) P reads COMPLETE, and iteration-v1/ holds the first accepted attempt.
        rc, said = self._cli("status")
        self.assertEqual(rc, 0, said)
        row = [x for x in said.splitlines() if f"issue_{P}" in x]
        self.assertTrue(row and row[0].startswith(state.COMPLETE), said)
        arch = d / "iteration-v1"
        first = (arch / "patch.diff").read_text(encoding="utf-8")
        self.assertIn("b line 3 - first fix", first)
        self.assertNotIn("round fix", first)
        self.assertIn(signoff.outcome_token(arch / "SUMMARY.md"), ("merged-wider", "accepted"))

    # -- the legs ----------------------------------------------------------------------------

    def test_a_a_failed_resolve_holds_p_and_merges_nothing_after_the_round(self):
        self._fresh()
        self.resolve_faults = 1
        self._run()
        sha = self._rec()["pushed"]["1"]
        self.assertEqual(len(self._merges(P)), 1, self.err)       # only the first, blocked one
        self.assertEqual(self._merges(P, since=self._round_push()), [])
        self.assertNotEqual(self.rc, 0)
        self.assertEqual(self._statuses()["T1"], f"replied:{sha}", self.err)
        self.assertEqual(len(self._posted("addPullRequestReviewThreadReply")), 1)
        self.assertTrue(self._lines("thread T1", "the resolve failed"), self.err)
        self.assertEqual(self.holds.get(P), "round", self.err)   # the run's "round" hold (F)
        self._q_not_built()

        # Its re-run (Q reaches P before wave 0) resolves T1, merges P and builds Q.
        self._run()
        self.assertEqual(self._posted("addPullRequestReviewThreadReply", self.mark), [],
                         self.err)
        self.assertEqual([t for t, _b in self._posted("resolveReviewThread", self.mark)], ["T1"])
        self.assertEqual(self._statuses()["T1"], f"resolved:{sha}")
        self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
        self._ended()
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.holds, {}, self.err)                 # an ended round holds nothing
        self.assertEqual(self.rc, 0, self.err)

    def test_a_the_rerun_after_a_failed_resolve_posts_no_second_reply_and_merges(self):
        sha = self._published()
        self._seed_replied(sha)
        self._run()
        self.assertEqual(self._posted("addPullRequestReviewThreadReply", self.mark), [],
                         self.err)
        self.assertEqual([t for t, _b in self._posted("resolveReviewThread", self.mark)], ["T1"])
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"})
        merges = self._merges(P, self.mark)
        self.assertEqual(len(merges), 1, self.err)
        self.assertTrue(self.fx._ancestor(sha, self._pin(merges[0])))
        self._ended()
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.results.get(Q), state.COMPLETE)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_b_the_host_decides_whether_our_reply_is_there(self):
        with self.subTest("our reply on the host, the record still open"):
            sha = self._published()
            self._thread_of("T1")["comments"].append({
                "body": f"{self.answers['T1']['reply']} (addressed in {sha})",
                "author": {"__typename": "User", "login": VIEWER[0]}})
            self.assertEqual(self._merge_wave(P), 0, self.err)
            self.assertEqual(self._posted("addPullRequestReviewThreadReply", self.mark), [])
            self.assertEqual([t for t, _b in self._posted("resolveReviewThread", self.mark)],
                             ["T1"])
            self.assertEqual(self._statuses()["T1"], f"resolved:{sha}")

        with self.subTest("the record says replied; the host shows no reply"):
            sha = self._published()
            self._seed_replied(sha, on_host=False)
            self.assertEqual(self._merge_wave(P), 0, self.err)
            self.assertEqual(self._posted("addPullRequestReviewThreadReply", self.mark),
                             [("T1", f"{self.answers['T1']['reply']} (addressed in {sha})")])
            self.assertEqual(self._statuses()["T1"], f"resolved:{sha}")

        with self.subTest("the record says replied; the host shows our reply and resolved"):
            sha = self._published()
            self._seed_replied(sha)
            self._thread_of("T1")["resolved"] = True
            self.assertEqual(self._merge_wave(P), 0, self.err)
            self.assertEqual(self._mutations(self.mark), [])
            self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"})
            self._ended()

    def test_c_a_paging_error_while_looking_for_our_reply_posts_nothing(self):
        self._published()
        self.page_fault.add("T1")
        self.assertNotEqual(self._merge_wave(P), 0)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._merges(P, self.mark), [])
        line = self._refused("thread T1")
        self.assertIn("to the end", line)
        self.assertIn("nothing was posted", line)
        self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})

    def test_c_the_cap_line_lists_a_replied_thread_as_still_open(self):
        # Brief C: `remark_round.exhausted` lists the threads that read `open` or
        # `replied:<sha>` (a reply posted, its resolve not yet done) as still open.
        sha = self._published()
        self._seed_replied(sha, on_host=False)
        line = remark_round.exhausted(self.cfg, self.cfg.bundle(P))
        self.assertIn(f"remark rounds exhausted for {PR}", line)
        self.assertIn("T1 a.py:12 by lint-bot", line)
        self.assertIn("T2 b.py:3 by codex-bot", line)
        self._edit_rec(lambda r: r["threads"]["T1"].update(status=f"resolved:{sha}"))
        line = remark_round.exhausted(self.cfg, self.cfg.bundle(P))
        self.assertNotIn("T1 a.py:12", line)
        self.assertIn("T2 b.py:3 by codex-bot", line)

    def test_d_a_head_without_the_round_commit_is_refused_before_any_mutation(self):
        sha = self._published()
        pinned = self._rec()["pinned_head"]
        self.head_override[P] = pinned
        self.assertNotEqual(self._merge_wave(P), 0)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertIn(f"{pinned} does not contain {sha}", self._refused())

    def test_e_a_thread_a_rounds_row_holds_gets_no_reply_and_is_declined(self):
        self._fresh()
        self.review_rows = ["T1 at a.py:12 needs a closer look by hand"]
        self._run()
        self.assertEqual(self._rec()["threads"]["T1"].get("verdict"), "held", self.err)
        self.assertEqual(self._mutations(), [], self.err)
        self.assertEqual(self._statuses(), {"T1": "declined", "T2": "declined"})
        self._ended()

    def test_e_a_round_bundle_is_marked_only_for_the_patch_its_round_published(self):
        # E: a round bundle counts as marked only when today's patch.diff hashes to what the
        # round's publish recorded; a changed patch.diff, or no hash, is not marked. Q's hold
        # line names a step that clears the hold, never a merge by hand: a PR merged by hand
        # does not end the round (no run takes P while it is not marked), and the named step
        # does, even after such a merge.
        def patch(data: bytes) -> None:
            (self.cfg.bundle(P) / "patch.diff").write_bytes(data)

        for what, change, step, fix in (
                ("patch.diff changed since the round's publish",
                 lambda: patch(self.saved + b"\n"),
                 "put back the patch.diff the round published", lambda: patch(self.saved)),
                ("no hash recorded for the round", lambda: self._edit_rec(lambda r: r.pop(HASHES)),
                 "set that entry to the file's sha256 by hand", self._seed_hash)):
            with self.subTest(what):
                sha = self._published()
                self.saved = (self.cfg.bundle(P) / "patch.diff").read_bytes()
                change()
                self._run()
                self.assertEqual(self._merges(P, self.mark), [], self.err)
                self.assertEqual(self._mutations(self.mark), [])
                self.assertEqual(self._pr_calls("ready", P, self.mark), [])
                held = self._lines(f"flow: issue_{Q} held")
                self.assertEqual(len(held), 1, self.err)
                self.assertIn("is not shown to be what its remark round published", held[0])
                self.assertIn(f'`{HASHES}["1"]` in its {ROUND}', held[0])
                self.assertIn("put back the patch.diff the round published", held[0])
                self.assertIn("set that entry to the file's sha256 by hand", held[0])
                self.assertIn("a merge by hand does not", held[0])
                self.assertNotIn("merge the PR by hand", held[0])
                self._not_ended()
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()

                # A merge by hand at the host does not clear it: the round stays, Q is held.
                self._land(P)
                self._run()
                self._not_ended()
                self.assertEqual(len(self._lines(f"flow: issue_{Q} held", step)), 1, self.err)
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()

                # The step the line names does: the run takes P at MERGED, proves the merge,
                # ends the round and builds Q.
                fix()
                self._run()
                self.assertEqual(self._merges(P, self.mark), [], self.err)
                self.assertEqual(self._ended()["head"], sha)
                self.assertTrue(self._built(Q), self.err)
                self.assertEqual(self.rc, 0, self.err)

    def test_e_each_hold_line_of_a_round_bundle_names_a_step_that_clears_it(self):
        # The other lines Q can be held with for a published round not ended: P not marked,
        # P's brief targeting another base, P's patch.diff unreadable. Each names a step that
        # lets a run take P (never a merge by hand), and taking it merges P, ends the round and
        # builds Q.
        def brief(old: str, new: str) -> None:
            b = self.cfg.bundle(P) / "brief.md"
            b.write_text(b.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")

        def patch(data: bytes) -> None:
            (self.cfg.bundle(P) / "patch.diff").write_bytes(data)

        cases = (
            ("not marked", lambda: self._edit_pub(lambda r: r.update(merge_eligible=False)),
             "set `merge_eligible` to true in its publish.json",
             lambda: self._edit_pub(lambda r: r.update(merge_eligible=True))),
            ("its brief targets another base",
             lambda: brief("org/repo @ main", "org/repo @ release"),
             "set its brief's `Repo + branch target` back to org/repo @ main",
             lambda: brief("org/repo @ release", "org/repo @ main")),
            ("its patch.diff cannot be read", lambda: patch(b"\xff\xfe not text\n"),
             "make its patch.diff readable again", lambda: patch(self.saved)))
        for what, change, step, fix in cases:
            with self.subTest(what):
                self._published()
                self.saved = (self.cfg.bundle(P) / "patch.diff").read_bytes()
                change()
                self._run()
                held = self._lines(f"flow: issue_{Q} held")
                self.assertEqual(len(held), 1, self.err)
                self.assertIn(step, held[0])
                self.assertIn("a merge by hand does not", held[0])
                self.assertNotIn("merge the PR by hand", held[0])
                self.assertEqual(self._merges(P, self.mark), [], self.err)
                self.assertEqual(self._mutations(self.mark), [])
                self._not_ended()
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()

                fix()
                self._run()
                self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
                self._ended()
                self.assertTrue(self._built(Q), self.err)
                self.assertEqual(self.rc, 0, self.err)

    def test_f_conversation_resolution_blocks_again_and_no_round_opens_past_the_cap(self):
        self._fresh(rule="conversations")
        self._run()
        sha = self._rec()["pushed"]["1"]
        self.assertEqual(self._rec()["rounds"], 1)
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"},
                         self.err)
        self.assertEqual(len(self._merges(P, since=self._round_push())), 1, self.err)
        line = self._lines("remark rounds exhausted")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn(PR, line[0])
        self.assertIn("T2 b.py:3", line[0])
        self._not_ended()
        self.assertIn("wave 0 did not merge; STOPPING", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_f_a_new_bot_thread_on_the_round_commit_opens_round_two_in_the_same_run(self):
        self._fresh(rounds=2)

        def new_thread() -> None:      # the bot reviews the round commit: T3, changes again
            self.threads[P].append(_thread("T3", "a.py", 14))
            self.cr[P] = True

        self.before_merge[(P, 2)] = new_thread
        self._run()
        rec = self._rec()
        self.assertEqual(rec["rounds"], 2, self.err)
        self.assertEqual({t: e["round"] for t, e in rec["threads"].items()},
                         {"T1": 1, "T2": 1, "T3": 2})
        self.assertTrue(self._lines(f"remark round 2 opened for {PR}", "T3 a.py:14"), self.err)
        self.assertFalse(self._lines(f"remark round 2 opened for {PR}", "T1"), self.err)
        r1, r2 = self._pub(P)["round_commits"]
        self.assertEqual(rec["pushed"], {"2": r2})
        self.assertEqual(self._posted("addPullRequestReviewThreadReply"),
                         [("T1", f"{self.answers['T1']['reply']} (addressed in {r1})"),
                          ("T3", f"{self.answers['T3']['reply']} (addressed in {r2})")])
        self.assertEqual(self._statuses(), {"T1": f"resolved:{r1}", "T2": "declined",
                                            "T3": f"resolved:{r2}"})
        self._ended()
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_f_rounds_left_and_no_new_thread_names_the_declined_ones_still_open(self):
        # F: a round is left, but the only thread still open is T2, which the round declined,
        # and the host (conversation resolution) blocks on it: no round opens, and one line
        # lists the declined threads still open.
        self._fresh(rounds=2, rule="conversations")
        self._run()
        sha = self._rec()["pushed"]["1"]
        self.assertEqual(self._rec()["rounds"], 1, self.err)
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"},
                         self.err)
        self.assertEqual(len(self._merges(P, since=self._round_push())), 1, self.err)
        line = self._lines(f"flow: issue_{P} — still open on {PR}", "recorded declined")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn("T2 b.py:3 by codex-bot", line[0])
        self.assertNotIn("T1", line[0])
        self.assertFalse(self._lines("remark rounds exhausted"), self.err)
        self._not_ended()
        self.assertIn("wave 0 did not merge; STOPPING", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_g_a_persons_comment_inside_a_bot_thread_holds_the_pr(self):
        body = "SECRET-PERSONS-WORDS: please keep the old loop"
        t1 = _thread("T1", "a.py", 12)
        t1["comments"].append({"body": body, "author": {"__typename": "User", "login": "alice"}})
        self._fresh(p_threads=[t1, _thread("T2", "b.py", 3, "codex-bot")])
        self._run()
        self.assertEqual(self._mutations(), [], self.err)
        self.assertEqual(self._merges(P, self._round_push()), [])
        self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})
        line = self._refused("thread T1")
        self.assertIn("alice", line)
        self.assertIn("Answer it and resolve the thread at the PR", line)   # a step that works
        self.assertNotIn(body, self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()
        # The reply step stopped the merge, not the remarks: the run says so, gives no cap line
        # (rounds are not the cause) and lists no thread as open, T2 (declined) included.
        said = self._lines(f"flow: issue_{P} — its merge was stopped by the reply step")
        self.assertEqual(len(said), 1, self.err)
        for wrong in ("remark rounds exhausted", "threads open in its", "still open on"):
            self.assertFalse(self._lines(wrong), self.err)
        self.assertIn("wave 0 did not merge; STOPPING", self.err)

        # Its re-run stops in the reply step before wave 0 the same way, and Q is told so.
        self._run()
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertEqual(len(self._lines(f"flow: issue_{P} — its merge was stopped by the "
                                         "reply step")), 1, self.err)
        self.assertFalse(self._lines("remark rounds exhausted"), self.err)
        held = self._lines(f"flow: issue_{Q} held")
        self.assertEqual(len(held), 1, self.err)
        self.assertIn("the reply step of its remark round stopped its merge", held[0])
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_g_once_the_human_resolves_the_thread_at_the_pr_a_rerun_goes_on(self):
        # Leg (g)'s hold is not forever: the human answers alice in T1 and resolves T1 at the
        # PR, as the stop line says. That resolve is the answer, so the re-run (before wave 0)
        # makes no call on T1 and records it resolved-elsewhere, merges P, ends the round and
        # builds Q.
        t1 = _thread("T1", "a.py", 12)
        t1["comments"].append({"body": "please keep the old loop",
                               "author": {"__typename": "User", "login": "alice"}})
        self._fresh(p_threads=[t1, _thread("T2", "b.py", 3, "codex-bot")])
        self._run()
        self.assertIn("alice", self._refused("thread T1"))
        self.assertEqual(self._merges(P, self._round_push()), [])
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        self._thread_of("T1")["comments"].append({
            "body": "We keep the new loop; it is what the remark asked for.",
            "author": {"__typename": VIEWER[1], "login": VIEWER[0]}})
        self._thread_of("T1")["resolved"] = True
        self._run()
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._statuses(), {"T1": "resolved-elsewhere", "T2": "declined"})
        self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
        self._ended()
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_g_a_persons_comment_beside_our_reply_holds_only_an_unresolved_thread(self):
        # After a failed resolve our reply is on T1, and then alice comments in it. While T1
        # is unresolved that holds P, with no resolve sent; once T1 reads resolved at the host
        # there is nothing left to do on it: no call, recorded resolved:<sha>, and P merges.
        sha = self._published()
        self._seed_replied(sha)
        self._thread_of("T1")["comments"].append({
            "body": "wait, this breaks the other caller",
            "author": {"__typename": "User", "login": "alice"}})
        self.assertNotEqual(self._merge_wave(P), 0)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertIn("a comment on it is by alice", self._refused("thread T1"))
        self.assertEqual(self._statuses()["T1"], f"replied:{sha}")
        self._not_ended()

        self._thread_of("T1")["resolved"] = True
        self.assertEqual(self._merge_wave(P), 0, self.err)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"})
        self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
        self._ended()

    def test_h_a_reply_answered_with_graphql_errors_is_a_failed_call(self):
        self._published()
        self.reply_fault = "errors"
        self.assertNotEqual(self._merge_wave(P), 0)
        self.assertEqual(len(self._posted("addPullRequestReviewThreadReply", self.mark)), 1)
        self.assertEqual(self._posted("resolveReviewThread", self.mark), [])
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertEqual(self._statuses()["T1"], "open")
        self.assertIn("GraphQL errors", self._refused("thread T1"))

    def test_i_a_thread_already_resolved_on_the_host_gets_no_call(self):
        self._published()
        self._thread_of("T1")["resolved"] = True
        self.assertEqual(self._merge_wave(P), 0, self.err)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._statuses(), {"T1": "resolved-elsewhere", "T2": "declined"})
        self._ended()

    def test_i_a_thread_the_host_no_longer_has_gets_no_call_and_a_hidden_one_holds(self):
        # The host no longer finds T1: its read answers NOT_FOUND (and `gh` exits 1), so the
        # PR's whole thread list decides — gone only when that list, read to the end, lacks it.
        with self.subTest("gone: the PR's thread list no longer has T1"):
            self._published()
            self._thread_of("T1")["gone"] = True
            self.assertEqual(self._merge_wave(P), 0, self.err)
            self.assertEqual(self._mutations(self.mark), [])
            self.assertEqual(self._statuses(), {"T1": "resolved-elsewhere", "T2": "declined"})
            self._ended()

        with self.subTest("NOT_FOUND, yet the PR still lists T1 (the account cannot see it)"):
            self._published()
            self.not_found.add("T1")
            self.assertNotEqual(self._merge_wave(P), 0)
            self.assertEqual(self._mutations(self.mark), [])
            self.assertEqual(self._merges(P, self.mark), [])
            line = self._refused("thread T1")
            self.assertIn("still lists it", line)
            self.assertIn("nothing was posted", line)
            self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})
            self._not_ended()

        with self.subTest("NOT_FOUND, and the PR's thread list cannot be read"):
            self._published()
            self._thread_of("T1")["gone"] = True
            self.list_fails = True
            self.assertNotEqual(self._merge_wave(P), 0)
            self.assertEqual(self._mutations(self.mark), [])
            self.assertEqual(self._merges(P, self.mark), [])
            self.assertIn("could not be read to the end", self._refused("thread T1"))
            self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})

    def test_i_a_thread_list_that_is_not_whole_never_shows_a_thread_gone(self):
        # T1 is still open on the host, but its read answers NOT_FOUND. The PR's thread list
        # then answers with exit 0 and leaves T1 out, or lists it with no id: with GraphQL
        # errors, with no `hasNextPage`, or with a thread that has no id. None of these is the
        # whole list, so T1 is not shown gone: nothing is posted or recorded, P is not merged,
        # the round does not end, Q stays held, and the run exits non-zero. Run as the
        # pre-wave step meets P (`flow_ids([Q])`).
        for shape in ("errors", "no-page-info", "no-id"):
            with self.subTest(list_shape=shape):
                self._published()
                self.not_found.add("T1")
                self.list_shape = shape
                self._run((Q,))
                self.assertEqual(self._mutations(self.mark), [], self.err)
                self.assertEqual(self._merges(P, self.mark), [], self.err)
                self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"}, self.err)
                self.assertFalse(self._thread_of("T1")["resolved"])
                line = self._refused("thread T1")
                self.assertIn("could not be read to the end", line)
                self.assertIn("nothing was posted", line)
                self._not_ended()
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()

    def test_j_a_closed_pr_is_refused_and_a_merged_one_ends_the_round(self):
        with self.subTest("the PR is CLOSED"):
            self._published()
            self.state_of[P] = "CLOSED"
            self.assertNotEqual(self._merge_wave(P, S), 0)
            self.assertEqual(self._mutations(self.mark), [])
            line = self._refused("CLOSED")
            self.assertIn("nothing was posted", line)
            self.assertEqual(self._merges(S, self.mark), [])
            self._not_ended()

        with self.subTest("the PR already merged into its target base with the round commit"):
            sha = self._published()
            self._land(P)
            self.assertEqual(self._merge_wave(P, S), 0, self.err)
            self.assertEqual(self._mutations(self.mark), [])
            self.assertEqual(self._merges(P, self.mark), [])
            self.assertEqual(self._ended()["head"], sha)
            self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})
            self.assertEqual(len(self._merges(S, self.mark)), 1, self.err)   # the wave goes on

    def test_k_a_record_write_that_fails_after_the_reply_is_not_posted_twice(self):
        sha = self._published()
        real = remark_round._write
        failed: list[Path] = []

        def write(path: Path, data: dict) -> None:
            t1 = ((data.get("threads") or {}).get("T1") or {}).get("status")
            if path.name == ROUND and t1 == f"replied:{sha}" and not failed:
                failed.append(path)
                raise OSError(28, "No space left on device")
            real(path, data)

        self.assertNotEqual(self._merge_wave(
            P, patches=[mock.patch.object(remark_round, "_write", write)]), 0)
        self.assertEqual(len(self._posted("addPullRequestReviewThreadReply", self.mark)), 1)
        self.assertEqual(self._posted("resolveReviewThread", self.mark), [])
        self.assertIn("No space left", self._refused("thread T1", ROUND))
        self.assertEqual(self._merge_wave(P), 0, self.err)
        self.assertEqual(self._posted("addPullRequestReviewThreadReply", self.mark), [])
        self.assertEqual(self._statuses()["T1"], f"resolved:{sha}")
        self._ended()

    def test_l_a_merge_still_queued_after_the_wait_is_recorded_and_p_stays_ready(self):
        self._fresh()
        self.cfg.merge_wait_secs = 30
        self.plan[(P, 2)] = "queue"
        self._run()
        rec = self._rec()
        self._not_ended()
        self.assertEqual(rec.get("merge_requested", {}).get("round"), 1, self.err)
        after = self._round_push()
        self.assertEqual(len(self._merges(P, after)), 1, self.err)
        self.assertEqual(self._undos(P, after), [])                  # P stays ready
        self.assertTrue(self._lines(f"issue_{P}", "queued"), self.err)
        self.assertIn("wave 0 did not merge; STOPPING", self.err)
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_l_re_runs_wait_for_a_queued_merge_and_end_the_round_once_it_lands(self):
        self._published()
        self.cfg.merge_wait_secs = 30
        self.plan[(P, 2)] = "queue"
        self._run()                                                  # merged, queued
        self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
        self.assertEqual(self._rec().get("merge_requested", {}).get("round"), 1, self.err)
        self._not_ended()
        self.assertEqual(self._undos(P, self.mark), [])
        self.assertTrue(self._lines(f"issue_{P}", "queued"), self.err)
        self.assertEqual(self.holds.get(P), "round", self.err)    # met live before wave 0
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        self._run()                                                  # still queued
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._undos(P, self.mark), [])
        self.assertTrue(self._lines("re-queue it at the PR", "merge_requested"), self.err)
        self._not_ended()
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        # A thread status the record cannot read (T1's `[]`) is not done, and never a crash
        # (iteration-10 sign-off): the next re-run still waits, with nothing posted, no second
        # `gh pr merge` and no ready-undo, and the queue lands P at its first poll.
        self._edit_rec(lambda r: r["threads"]["T1"].update(status=[]))
        slept: list[int] = []

        def land(secs) -> None:                                      # the queue lands it
            slept.append(secs)
            if self.state_of.get(P) != "MERGED":
                self._land(P)

        self._run(patches=[mock.patch.object(merge, "_sleep", land)])
        self.assertEqual(len(slept), 1, self.err)
        self._ended()
        self.assertIn("merge_requested", self._rec())                # kept beside `ended`
        self.assertEqual(self._statuses()["T1"], [])
        self.assertTrue(self._lines(f"issue_{P}", "Thread(s) T1 of the round are not resolved"),
                        self.err)
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertEqual(self._undos(P, self.mark), [])
        self.assertEqual(self._mutations(self.mark), [])
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_l_a_failed_read_after_the_merge_request_still_records_it(self):
        # `gh pr merge` exits 0 (a queue takes it) and the read right after it fails: the
        # request is recorded all the same, so the re-run only waits — no second `gh pr merge`
        # and no `gh pr ready --undo`, which would pull the PR out of the queue.
        self._fresh()
        self.cfg.merge_wait_secs = 30

        def queue_then_fail_the_read() -> str:
            self.view_faults[P] = 1
            return "queue"

        self.plan[(P, 2)] = queue_then_fail_the_read
        self._run()
        after = self._round_push()
        self.assertEqual(len(self._merges(P, after)), 1, self.err)
        self.assertEqual(self._rec().get("merge_requested", {}).get("round"), 1, self.err)
        self._not_ended()
        self.assertEqual(self._undos(P, after), [])
        line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended", "could not be read")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn("merge_requested` is recorded", line[0])
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        self._run()                                       # reads work again; still queued
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._undos(P, self.mark), [], self.err)
        self.assertEqual(self._pr_calls("ready", P, self.mark), [])
        self._not_ended()
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        self._land(P)                                     # the queue lands it
        self._run()
        self._ended()
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_m_the_already_merged_path_at_a_head_without_the_round_commit(self):
        for requires in ("all", "required"):
            with self.subTest(merge_requires=requires):
                self._fresh()
                self.cfg.merge_requires = requires
                self.plan[(P, 2)] = lambda: f"already:{self._rec()['pinned_head']}"
                self._run()
                rec = self._rec()
                sha, pinned = rec["pushed"]["1"], rec["pinned_head"]
                self.assertEqual(len(self._merges(P, self._round_push())), 1, self.err)
                self._not_ended()
                line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended")
                self.assertEqual(len(line), 1, self.err)
                self.assertIn(pinned, line[0])
                self.assertIn(sha, line[0])
                self.assertEqual(self.holds.get(P), "round", self.err)
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()

    def test_n_two_no_change_rounds_then_a_queued_merge(self):
        self._fresh(rounds=2)
        self.round_edits = {}
        for tid in ("T1", "T2", "T3"):
            self.answers[tid] = {"addressed": False, "reply": f"Kept as it is ({tid})."}
        self.before_merge[(P, 2)] = lambda: self.threads[P].append(_thread("T3", "a.py", 14))
        self.plan[(P, 3)] = "queue"
        self._run()
        rec = self._rec()
        self.assertEqual(rec["rounds"], 2, self.err)
        self.assertEqual(rec["pushed"], {"2": "no-change"})       # the current round's entry
        self.assertNotIn("round_commits", self._pub(P))           # neither round pushed one
        self.assertEqual(rec.get("merge_requested", {}).get("round"), 2, self.err)
        self.assertEqual(self._mutations(), [])
        self._not_ended()
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        # The queue lands it. The re-run takes P (marked per E) by the hash round 2's own
        # publish recorded, never one a test seeds: with no hash for its round P is not taken
        # and Q stays held. It ends the round with no second `gh pr merge`, and builds Q.
        self._land(P)
        self._run()
        self.assertEqual(self._ended()["head"], self._rec()["pinned_head"])
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._undos(P, self.mark), [])
        self.assertEqual(self._mutations(self.mark), [])
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_n_the_rerun_takes_a_no_change_round_by_its_hash_and_ends_it(self):
        # As two accepted no-change rounds whose merge was queued leave it, from a world whose
        # round 1 changed nothing: round 2 for a new thread T3, published by the publisher
        # itself, which records its `no-change` entry and the hash of the patch.diff it read
        # (this test seeds neither), then `merge_requested`. The queue then lands it.
        self._fresh(rounds=2)
        self.round_edits = {}
        for tid in ("T1", "T2", "T3"):
            self.answers[tid] = {"addressed": False, "reply": f"Kept as it is ({tid})."}
        self._run()
        rec = self._rec()
        self.assertEqual(rec["pushed"], {"1": "no-change"}, self.err)
        pinned = rec["pinned_head"]

        def two_rounds(r: dict) -> None:
            r["rounds"] = 2
            for tid in ("T1", "T2"):
                r["threads"][tid]["status"] = "declined"
            r["threads"]["T3"] = {**r["threads"]["T1"], "path": "a.py", "line": 14,
                                  "round": 2, "status": "declined", "verdict": "declined"}
            r["pushed"] = {}
            r.pop(HASHES, None)

        self._edit_rec(two_rounds)
        self.assertEqual(self._publish(P), 0, self.err)
        self.assertEqual(self._rec()["pushed"], {"2": "no-change"}, self.err)
        self._edit_rec(lambda r: r.update(merge_requested={"round": 2, "head": pinned,
                                                           "date": TODAY}))
        self.threads[P].append(_thread("T3", "a.py", 14))
        self._land(P)
        archives = re.compile(rf"issue_{P}/iteration-v\d+/patch\.diff$")
        read: list[str] = []
        real = {name: getattr(Path, name) for name in ("read_bytes", "read_text", "open")}

        def spy(name):
            def wrapped(path, *a, **k):
                read.append(str(path))
                return real[name](path, *a, **k)
            return wrapped

        self._run(patches=[mock.patch.object(Path, name, spy(name)) for name in real])
        self.assertEqual(self._ended()["head"], pinned)
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)
        self.assertEqual([p for p in read if archives.search(p)], [])
        self.assertEqual([c for c in self.calls[self.mark:]
                          if any(re.search(rf"issue_{P}/iteration-v\d+", x) for x in c)], [])

    def test_o_a_retry_with_a_new_thread_opens_round_two_before_wave_0(self):
        sha = self._published()
        self._seed_replied(sha)                       # after a failed resolve of T1
        self.cfg.remark_rounds = 2
        self.cfg.max_passes = 1
        self.threads[P].append(_thread("T3", "a.py", 14))
        self.cr[P] = True                             # the bot asks for changes again
        self._run()
        self.assertTrue(self._lines(f"remark round 2 opened for {PR}", "T3 a.py:14"), self.err)
        rec = self._rec()
        self.assertEqual(rec["rounds"], 2)
        r2 = rec["pushed"]["2"]
        self.assertEqual([t for t, _b in self._posted("addPullRequestReviewThreadReply",
                                                        self.mark)], ["T3"])
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined",
                                            "T3": f"resolved:{r2}"})
        self._ended()
        self.assertEqual(self.state_of.get(P), "MERGED")
        # Q, the run's only wave, is still driven: the pre-wave round spent no wave's pool.
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.results.get(Q), state.COMPLETE)
        self.assertEqual(self.rc, 0, self.err)

    def test_p_a_sibling_with_its_own_remarks_opens_its_own_round_in_the_same_run(self):
        self._fresh(s_threads=[_thread("T4", "c.py", 2)])
        self._run()
        self.assertTrue(self._lines(f"remark round 1 opened for {_url(S)}"), self.err)
        self._ended(P)
        self._ended(S)
        self.assertEqual(self._statuses(S), {"T4": f"resolved:{self._rec(S)['pushed']['1']}"})
        self.assertEqual((self.state_of.get(P), self.state_of.get(S)), ("MERGED", "MERGED"))
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_q_a_merge_into_another_base_does_not_end_the_round(self):
        self._fresh()
        self.plan[(P, 2)] = "other-base:release"
        self._run()
        sha = self._rec()["pushed"]["1"]
        self.assertEqual(self.merged_base.get(P), "release", self.err)
        self.assertTrue(self.fx._ancestor(sha, self.merged_at[P]))
        self._not_ended()
        line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn("`release`", line[0])
        self.assertIn("`main`", line[0])
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        # An `ended` entry that is not whole, as the merge step writes it, is no end: one put
        # in the record by hand with no date (or with a field missing or unreadable) leaves the
        # round live. Nor is a whole one whose base is not P's target base: here the entry and
        # the host say `release` while P's brief and publish.json say `main`. So the re-run (P
        # met before wave 0) reads the host again, finds the merge into `release`, and Q stays
        # held, never built from `main` without P's work, with a line naming both bases.
        for what, change in (
                ("no date", lambda e: e.pop("date")),
                ("a date that is no date", lambda e: e.update(date="2026-13-45")),
                ("no base", lambda e: e.pop("base")),
                ("a head that is no commit sha", lambda e: e.update(head=BRANCH)),
                ("no round", lambda e: e.pop("round")),
                ("a whole entry for another base", lambda e: e.update(base="release"))):
            with self.subTest(what):
                self._fresh()
                self.plan[(P, 2)] = "other-base:release"
                self._run()
                self.assertEqual(self.merged_base.get(P), "release", self.err)
                self._not_ended()
                entry = {"round": 1, "head": self.merged_at.get(P), "base": "main",
                         "date": TODAY}
                change(entry)
                self._edit_rec(lambda r, entry=entry: r.update(ended=entry))
                self._run((Q,))
                self.assertEqual(self._rec()["ended"], entry)          # left as it was
                self.assertEqual(self._merges(P, self.mark), [], self.err)
                line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended", "`release`")
                self.assertEqual(len(line), 1, self.err)
                self.assertIn("its target base is `main`", line[0])
                self.assertEqual(self.holds.get(P), "round", self.err)
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()
                if entry.get("base") == "release":
                    # The round's own line (cleanup's row, a hold's way out) says so too.
                    said = remark_round.line(self.cfg.bundle(P))
                    self.assertIn("is not ended", said)
                    self.assertIn("merged into `release`, but its target base is `main`", said)

    def test_q_merged_into_the_target_on_a_record_that_does_not_count_there(self):
        # D's right-base proof is both: the host's base is the target AND `merged.counts_into`
        # holds for the publish record. Here the host reports the target, `main`, but the
        # record names `release`, so no dependent would count the merge, and the round stays.
        sha = self._published()
        self._edit_pub(lambda r: r.update(base="release"))
        self._land(P)
        self.assertNotEqual(self._merge_wave(P), 0)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertEqual(self.merged_base.get(P, "main"), "main")
        self.assertTrue(self.fx._ancestor(sha, self.merged_at[P]))
        self._not_ended()
        line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn("@ release", line[0])
        self.assertIn("does not count as one into", line[0])

    def test_r_a_merged_read_late_after_the_wait_is_used_up_still_ends_the_round(self):
        self._fresh()
        self.cfg.merge_wait_secs = 15          # the rollup's confirm read uses it all up
        self.plan[(P, 2)] = "late"
        self._run()
        rec = self._rec()
        self._ended()
        self.assertNotIn("merge_requested", rec)
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_s_a_dry_run_prints_the_reply_plan_and_sends_nothing(self):
        sha = self._published()
        before = {n: (self.cfg.bundle(n) / f).read_bytes()
                  for n, f in ((P, ROUND), (P, "publish.json"), (S, "publish.json"))}
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="stub")
        self.assertEqual(self._merge_wave(P, S, dry=True), 0, self.err)
        self.assertEqual([c for c in self.calls[self.mark:] if c[:1] == ["gh"]], [])
        self.assertEqual({n: (self.cfg.bundle(n) / f).read_bytes()
                          for n, f in ((P, ROUND), (P, "publish.json"), (S, "publish.json"))},
                         before)
        mine = [x for x in self.out.splitlines() if x.startswith(f"merge --dry-run — issue_{P}:")]
        self.assertTrue(any("addPullRequestReviewThreadReply on thread T1" in x
                            and f"(addressed in {sha})" in x for x in mine), self.out)
        self.assertTrue(any("resolveReviewThread on thread T1" in x for x in mine), self.out)
        self.assertTrue(any("T2" in x and "declined" in x for x in mine), self.out)
        self.assertEqual(mine[-1], f"merge --dry-run — issue_{P}: gh pr merge {PR} --merge")
        # A bundle with no round: exactly today's plan.
        self.assertEqual([x for x in self.out.splitlines() if f"issue_{S}" in x],
                         [f"merge --dry-run — issue_{S}: gh pr merge {_url(S)} --merge"])

    def test_s_a_dry_run_refuses_where_the_live_step_refuses(self):
        # The dry run judges the record as the live step does: records that disagree on the
        # round commit, a status or a verdict the step does not know, and an empty reply each
        # make it print the refusal the live step hits, with no `gh pr merge` line, no `gh`
        # call and nothing written — and stop there, as the live wave would (S is not
        # planned). The live step then refuses with the same words, posting nothing.
        other = "0" * 40
        for what, change, said in (
                ("records disagree on the round commit",
                 lambda: self._edit_pub(lambda r: r.update(round_commits=[])),
                 "`round_commits` is empty or absent"),
                ("a status the step does not know",
                 lambda: self._edit_rec(lambda r: r["threads"]["T1"].update(
                     status=f"replied:{other}")),
                 f"its status in {ROUND} is 'replied:{other}'"),
                ("a thread resolved for another commit",
                 lambda: self._edit_rec(lambda r: r["threads"]["T1"].update(
                     status=f"resolved:{other}")),
                 f"its status in {ROUND} is 'resolved:{other}'"),
                ("a verdict the step does not know",
                 lambda: self._edit_rec(lambda r: r["threads"]["T2"].update(verdict="maybe")),
                 f"its verdict in {ROUND} is 'maybe'"),
                ("an empty reply",
                 lambda: self._edit_rec(lambda r: r["threads"]["T1"].update(reply=" ")),
                 f"its reply in {ROUND} is empty")):
            with self.subTest(what):
                self._published()
                change()
                files = ((P, ROUND), (P, "publish.json"), (S, "publish.json"))
                before = {n: (self.cfg.bundle(n) / f).read_bytes() for n, f in files}
                self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="stub")
                self.assertNotEqual(self._merge_wave(P, S, dry=True), 0, self.err)
                self.assertEqual([c for c in self.calls[self.mark:] if c[:1] == ["gh"]], [])
                self.assertEqual({n: (self.cfg.bundle(n) / f).read_bytes() for n, f in files},
                                 before)
                mine = [x for x in self.out.splitlines()
                        if x.startswith(f"merge --dry-run — issue_{P}:")]
                refusal = [x for x in mine if "would refuse" in x]
                self.assertEqual(len(refusal), 1, self.out)
                self.assertIn(said, refusal[0])
                self.assertEqual(mine[-1], refusal[0], self.out)
                self.assertFalse([x for x in mine if "would post" in x or "gh pr merge" in x
                                  and x.endswith("--merge")], self.out)
                self.assertFalse([x for x in self.out.splitlines() if f"issue_{S}" in x])

                self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
                self.assertNotEqual(self._merge_wave(P), 0)
                self.assertIn(said, self._refused())
                self.assertEqual(self._mutations(self.mark), [])
                self.assertEqual(self._merges(P, self.mark), [])

    def test_s_a_dry_run_of_a_requested_merge_plans_no_second_merge(self):
        # With `merge_requested` in the record the live step only waits for the PR to read
        # MERGED, with no second `gh pr merge`; the dry run says that, and prints no merge.
        sha = self._published()
        self._edit_rec(lambda r: r.update(merge_requested={"round": 1, "head": sha,
                                                           "date": TODAY}))
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="stub")
        self.assertEqual(self._merge_wave(P, dry=True), 0, self.err)
        self.assertEqual([c for c in self.calls[self.mark:] if c[:1] == ["gh"]], [])
        mine = [x for x in self.out.splitlines() if x.startswith(f"merge --dry-run — issue_{P}:")]
        self.assertTrue(any("would only wait for the PR to read MERGED" in x for x in mine),
                        self.out)
        self.assertFalse([x for x in mine if "gh pr merge" in x and x.endswith("--merge")],
                         self.out)
        self.assertFalse([x for x in mine if "would post" in x], self.out)

    def test_u_records_that_disagree_on_the_round_commit_post_nothing(self):
        for what, commits in (("empty", []), ("an older commit", None)):
            with self.subTest(round_commits=what):
                sha = self._published()
                older = self._rec()["pinned_head"]
                self._edit_pub(lambda r: r.update(round_commits=commits if commits is not None
                                                  else [older]))
                self.assertNotEqual(self._merge_wave(P), 0)
                self.assertEqual(self._mutations(self.mark), [])
                self.assertEqual(self._merges(P, self.mark), [])
                line = self._refused()
                self.assertIn(sha, line)
                self.assertIn(older if commits is None else "is empty or absent", line)
                self.assertIn("by hand", line)

    def test_v_our_suffix_from_anyone_else_is_a_persons_comment(self):
        # The last: the viewer is Bot `svc[bot]`, and a User `svc` (the same bare login, another
        # kind of account) posts our suffix: not ours, so a person's (decision 5: login AND
        # kind). Each hold ends the way leg (g)'s does: once the human resolves T1 at the PR,
        # the next merge makes no call on it, records it resolved-elsewhere and merges P.
        for who, kind, viewer in (("mallory", "User", VIEWER), ("codex-bot", "Bot", VIEWER),
                                  ("svc", "User", ("svc[bot]", "Bot"))):
            with self.subTest(author=who, kind=kind, viewer=viewer):
                sha = self._published()
                self.viewer = viewer
                self._thread_of("T1")["comments"].append({
                    "body": f"Looks done to me (addressed in {sha})",
                    "author": {"__typename": kind, "login": who}})
                self.assertNotEqual(self._merge_wave(P), 0)
                self.assertEqual(self._mutations(self.mark), [])
                self.assertEqual(self._merges(P, self.mark), [])
                line = self._refused("thread T1")
                self.assertIn(f"a comment on it is by {who} and is neither", line)
                self.assertIn("Answer it and resolve the thread at the PR", line)
                self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})

                self._thread_of("T1")["resolved"] = True
                self.assertEqual(self._merge_wave(P), 0, self.err)
                self.assertEqual(self._mutations(self.mark), [])
                self.assertEqual(self._statuses(), {"T1": "resolved-elsewhere", "T2": "declined"})
                self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
                self._ended()

    def test_w_a_squash_merge_of_a_deleted_branch_is_proven_through_its_pull_ref(self):
        def behind() -> None:              # main moves, so P's merged head is an update merge
            self.fx._push_from_human({"z.txt": "someone else's change\n"}, to="main")

        for kept in (True, False):
            with self.subTest(refs_pull_head=kept):
                self._fresh()
                self.pull_refs = kept
                self.before_merge[(P, 1)] = behind
                self.plan[(P, 2)] = "squash"
                self._run()
                sha = self._rec()["pushed"]["1"]
                self.assertFalse(self.fx._has(BRANCH))
                self.assertNotEqual(self.merged_at[P], sha)
                if kept:
                    self.assertTrue(self.fx._ancestor(sha, self._ended()["head"]))
                    self.assertTrue(self._built(Q), self.err)
                    self.assertEqual(self.rc, 0, self.err)
                else:
                    self._not_ended()
                    line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended")
                    self.assertEqual(len(line), 1, self.err)
                    self.assertIn(f"object missing is refs/pull/{P}/head", line[0])
                    self.assertNotEqual(self.rc, 0)
                    self._q_not_built()

    def test_x_an_ended_round_is_not_published_reverted_or_cleaned_up(self):
        self._fresh()
        self._run()
        self._ended()
        d = self.cfg.bundle(P)
        mark = len(self.calls)
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(io.StringIO()))
            self.assertEqual(publish.publish(self.cfg, P, by="T", today=TODAY), 0)
            self.assertEqual(revert.revert(self.cfg, P, by="T", today=TODAY), 1)
            row = cleanup._plan_bundle(self.cfg, d, issue_side=True, repo="org/repo", by="T",
                                       today=TODAY)
        self.assertEqual([c for c in self.calls[mark:] if c[:1] == ["git"] and "push" in c], [])
        self.assertIsNotNone(row)
        self.assertIn("no action", row.plan)
        self.assertIn("ended", row.plan)

    def test_x_an_ended_entry_for_another_round_does_not_end_this_one(self):
        # `ended` counts only for the record's current round: a stale one for another round
        # is not an end, so the run answers round 1's threads, merges P and ends round 1.
        sha = self._published()
        stale = {"round": 2, "head": sha, "base": "main", "date": TODAY}
        self._edit_rec(lambda r: r.update(ended=stale))
        self._run()
        self.assertEqual(self._posted("addPullRequestReviewThreadReply", self.mark),
                         [("T1", f"{self.answers['T1']['reply']} (addressed in {sha})")],
                         self.err)
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"})
        self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
        self.assertEqual(self._ended()["round"], 1)
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_y_a_round_not_accepted_is_not_merged_and_stops_the_wave(self):
        self._fresh()
        self.decisions[P] = ["accept", "discontinue"]  # the round itself is discontinued
        self._run()
        d = self.cfg.bundle(P)
        self.assertEqual(state.state(d), state.DISCONTINUED, self.err)
        self.assertEqual(len(self._merges(P)), 1, self.err)       # only the first, blocked one
        self.assertTrue(self._lines(remark_round.line(d)), self.err)
        self.assertIn("discontinued", remark_round.line(d))
        self.assertIn("wave 0 did not merge; STOPPING", self.err)
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_y_a_published_round_whose_pr_is_closed_is_not_taken_and_q_is_told_why(self):
        self._published()
        self.state_of[P] = "CLOSED"
        self._run((Q,))
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertEqual(self._mutations(self.mark), [])
        held = self._lines(f"flow: issue_{Q} held")
        self.assertEqual(len(held), 1, self.err)
        self.assertIn("its PR is closed, so no merge-mode run merges it", held[0])
        self.assertNotIn(remark_round.line(self.cfg.bundle(P)), held[0])
        self._q_not_built()

    def test_y_q_is_told_when_the_state_of_ps_pr_cannot_be_read(self):
        # D: a published round not ended whose PR's state cannot be read is not taken before
        # wave 0, and its dependent's line says so — never the round's own line.
        self._published()
        self.view_faults[P] = 10 ** 6                  # every `gh pr view` of P fails
        self._run((Q,))
        self.assertEqual(self._merges(P, self.mark), [])
        self.assertEqual(self._mutations(self.mark), [])
        held = self._lines(f"flow: issue_{Q} held")
        self.assertEqual(len(held), 1, self.err)
        self.assertIn("its PR's state could not be read; re-run", held[0])
        self.assertNotIn(remark_round.line(self.cfg.bundle(P)), held[0])
        self._q_not_built()

    def test_z_our_reply_is_told_by_the_viewers_bare_login_and_kind(self):
        for what, viewer, author, bots in (
                ("a Bot viewer `svc[bot]`, our reply by Bot `svc`", ("svc[bot]", "Bot"),
                 ("svc", "Bot"), BOTS),
                ("the viewer's login listed in review_bots", ("svc[bot]", "Bot"),
                 ("svc", "Bot"), [*BOTS, "svc"])):
            with self.subTest(what):
                sha = self._published()
                self.viewer = viewer
                self.cfg.review_bots = list(bots)
                self._seed_replied(sha, by=author)
                self.assertEqual(self._merge_wave(P), 0, self.err)
                self.assertEqual(self._posted("addPullRequestReviewThreadReply", self.mark), [])
                self.assertEqual([t for t, _b in self._posted("resolveReviewThread", self.mark)],
                                 ["T1"])
                self.assertEqual(self._statuses()["T1"], f"resolved:{sha}")
                self._ended()

    def test_aa_a_failed_merge_requested_write_names_the_manual_step(self):
        self._published()
        self.plan[(P, 2)] = "queue"
        real = remark_round._write

        def write(path: Path, data: dict) -> None:
            if path.name == ROUND and "merge_requested" in data:
                raise OSError(28, "No space left on device")
            real(path, data)

        self._run(patches=[mock.patch.object(remark_round, "_write", write)])
        self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
        rec = self._rec()
        self.assertNotIn("merge_requested", rec)
        self._not_ended()
        line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended", "queued")
        self.assertEqual(len(line), 1, self.err)
        for part in (ROUND, "No space left", "Do not re-run until the PR reads MERGED",
                     "add the entry by hand"):
            self.assertIn(part, line[0])
        self.assertEqual(self._undos(P, self.mark), [])
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_aa_a_merge_requested_entry_that_cannot_be_read_still_means_wait(self):
        # Any entry means wait: no second `gh pr merge`, no `gh pr ready --undo`. One that is
        # not a whole request for the current round (its `round`, a commit `head`, a `date`)
        # also gets the hint to remove it if it is stale; a whole one does not.
        for what, entry, stale in (
                ("not an object", lambda sha: "not an entry", True),
                ("only its round", lambda sha: {"round": 1}, True),
                ("a head that is no commit sha",
                 lambda sha: {"round": 1, "head": BRANCH, "date": TODAY}, True),
                ("no date", lambda sha: {"round": 1, "head": sha}, True),
                ("another round", lambda sha: {"round": 2, "head": sha, "date": TODAY}, True),
                ("a whole request", lambda sha: {"round": 1, "head": sha, "date": TODAY},
                 False)):
            with self.subTest(what):
                sha = self._published()
                self._edit_rec(lambda r: r["threads"]["T1"].update(status=f"resolved:{sha}"))
                self._edit_rec(lambda r: r.update(merge_requested=entry(sha)))
                self._run()
                self.assertEqual(self._merges(P, self.mark), [], self.err)
                self.assertEqual(self._undos(P, self.mark), [])
                self.assertEqual(self._mutations(self.mark), [])
                waits = self._lines(f"merge: issue_{P} ({PR}) — its merge was requested")
                self.assertEqual(len(waits), 1, self.err)
                self.assertEqual("remove it if it is stale" in waits[0], stale, waits[0])
                self.assertEqual(self._rec()["merge_requested"], entry(sha))
                self._not_ended()
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()

    def test_aa_a_merge_requested_entry_on_a_closed_pr_is_refused_and_kept(self):
        sha = self._published()
        entry = {"round": 1, "head": sha, "date": TODAY}
        self._edit_rec(lambda r: r.update(merge_requested=entry))
        self.state_of[P] = "CLOSED"
        # A re-run does not take a closed PR before wave 0; Q is told why.
        self._run()
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._rec().get("merge_requested"), entry)
        self.assertTrue(self._lines(f"flow: issue_{Q} held", "its PR is closed"), self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()
        # Its merge step, reached, refuses it at its first read: nothing posted, the entry kept.
        self.assertNotEqual(self._merge_wave(P), 0)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._mutations(self.mark), [])
        line = self._refused("CLOSED")
        self.assertIn("nothing was posted", line)
        self.assertIn("reopen the PR, or remove the entry", line)
        self.assertEqual(self._rec().get("merge_requested"), entry)

    def test_ab_a_pr_merged_before_the_reply_step_ends_the_round_past_bad_settings(self):
        sha = self._published()
        self._land(P)
        self.cfg.expected_checks_error = "[driver].expected_checks is malformed (a test)"
        self._run()
        for verb in ("ready", "edit", "merge"):
            self.assertEqual(self._pr_calls(verb, P, self.mark), [], verb)
        self.assertEqual(self._mutations(self.mark), [])
        self.assertEqual(self._ended()["head"], sha)

    # -- carried from the previous attempt's sign-off ---------------------------------------

    def test_threads_the_record_cannot_say_hold_p_and_q_with_nothing_posted(self):
        # A round record whose threads cannot be read never reads as "nothing to do": the
        # merge step refuses before any mutation, P is not merged, and Q stays held.
        self._published()
        self._edit_rec(lambda r: r.update(threads=list(r["threads"].values())))
        self._run()
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        line = self._refused("cannot be read")
        self.assertIn("`threads` is list", line)
        self.assertIn("nothing was posted", line)
        self._not_ended()
        self.assertEqual(self.holds.get(P), "round", self.err)    # met live before wave 0
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        for what, change, said in (
                ("an entry that is not an object",
                 lambda r: r["threads"].update(T1="open"), "thread T1 is"),
                ("an entry with no round", lambda r: r["threads"]["T1"].pop("round"),
                 "thread T1 is"),
                ("an entry of a round the record does not have",
                 lambda r: r["threads"]["T1"].update(round=2), "names no round from 1 to 1"),
                ("no thread of the current round", lambda r: r.update(threads={}),
                 "no thread in it is of round 1"),
                ("a `rounds` that is no round number", lambda r: r.update(rounds="1"),
                 "`rounds` is \"1\"")):
            with self.subTest(what):
                sha = self._published()
                self._edit_rec(change)
                self.assertNotEqual(self._merge_wave(P), 0)
                self.assertEqual(self._mutations(self.mark), [])
                self.assertEqual(self._merges(P, self.mark), [])
                line = self._lines(f"!!! merge: issue_{P} ({PR}) was NOT merged",
                                   "cannot be read")
                self.assertEqual(len(line), 1, self.err)
                self.assertIn(said, line[0])
                self.assertEqual(self.fx._tip(BRANCH), sha)
                self._not_ended()

    def test_a_merge_gate_that_stops_a_published_round_gives_no_cap_line(self):
        # After the reply step a merge gate stops P (a failing check). That is no review
        # remark: no round opens, and the cap line is not said though the cap is reached, so
        # nothing points the human at [driver].remark_rounds.
        sha = self._published()
        self.rollup[P] = "fail"
        self._run()
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"},
                         self.err)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(len(self._lines(f"!!! merge: issue_{P} ({PR}) was NOT merged",
                                         "FAILING")), 1, self.err)
        self.assertFalse(self._lines("remark rounds exhausted"), self.err)
        held = self._lines(f"flow: issue_{Q} held")
        self.assertEqual(len(held), 1, self.err)
        self.assertIn("did not pass the merge gates", held[0])
        self._not_ended()
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        # Once the check is green, the re-run's reply step finds T1 resolved:<sha> and T2
        # declined — nothing left to do, no call — and P merges, the round ends, Q builds.
        self.rollup[P] = "pass"
        self._run()
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"})
        self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
        self._ended()
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_a_head_rewritten_after_the_reply_step_is_never_merged(self):
        # G: after the reply step named the round commit in its replies, the PR's branch is
        # force-pushed back to the pre-round head (at the ready-mark). Under "all" the head the
        # merge would be pinned to no longer holds the round commit, so no `gh pr merge` is
        # asked for. Under "required" no gate reads the head again, so the merge is pinned to
        # the head the reply step read, and the host refuses it: the host here merges only the
        # head a pin names, as a real one does. Either way P is not merged and stays OPEN.
        for requires in ("all", "required"):
            with self.subTest(merge_requires=requires):
                sha = self._published()
                self.cfg.merge_requires = requires
                pinned = self._rec()["pinned_head"]

                def rewrite(pinned: str = pinned) -> None:
                    sb._git(self.fx.human, "fetch", "-q", "origin")
                    sb._git(self.fx.human, "push", "-q", "--force", "origin",
                            f"{pinned}:refs/heads/{BRANCH}")

                self.on_ready[P] = rewrite
                self.assertNotEqual(self._merge_wave(P), 0)
                self.assertEqual(self._statuses(), {"T1": f"resolved:{sha}", "T2": "declined"},
                                 self.err)
                self.assertEqual(self.fx._tip(BRANCH), pinned)
                merges = self._merges(P, self.mark)
                if requires == "all":
                    self.assertEqual(merges, [], self.err)
                    line = self._lines(f"!!! merge: issue_{P} ({PR}) was NOT merged",
                                       "does not contain")
                    self.assertEqual(len(line), 1, self.err)
                    self.assertIn(sha, line[0])
                else:
                    self.assertEqual([self._pin(m) for m in merges], [sha], self.err)
                    self.assertTrue(self._lines(f"!!! merge: issue_{P} ({PR}) did not merge"),
                                    self.err)
                self.assertEqual(self.state_of.get(P, "OPEN"), "OPEN")
                self.assertEqual(len(self._undos(P, self.mark)), 1, self.err)   # it was readied
                self._not_ended()

    # -- carried from the iteration-7 sign-off ----------------------------------------------

    def test_u_records_that_name_two_prs_post_nothing_and_merge_nothing(self):
        # publish.json names another PR than the round's, at the same head: the replies would
        # go to the round's PR (its threads) and the merge to the other one, which the host
        # would report merged, ending the round while the round's PR stays open. The records
        # must name one PR: nothing is posted, neither PR is merged, the round does not end,
        # Q stays held. A dry run refuses the same way. The run names Q alone, so P is met
        # only by the merge before wave 0, which alone puts it in the run's "round" hold.
        sha = self._published()
        other = _url("51")
        self._edit_pub(lambda r: r.update(pr_url=other))
        self.head_override["51"] = sha
        self.plan[("51", 1)] = f"already:{sha}"
        self._run((Q,))
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._merges(P, self.mark) + self._merges("51", self.mark), [],
                         self.err)
        line = self._lines(f"!!! merge: issue_{P} ({other}) was NOT merged", "disagree")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn(repr(other), line[0])
        self.assertIn(repr(PR), line[0])
        self.assertIn("Nothing was posted", line[0])
        self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})
        self.assertEqual(self.state_of.get(P, "OPEN"), "OPEN")
        self._not_ended()
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="stub")
        self.assertNotEqual(self._merge_wave(P, dry=True), 0, self.err)
        self.assertEqual([c for c in self.calls[self.mark:] if c[:1] == ["gh"]], [])
        refusal = [x for x in self.out.splitlines() if "would refuse" in x]
        self.assertEqual(len(refusal), 1, self.out)
        self.assertIn(repr(other), refusal[0])
        self.assertIn(repr(PR), refusal[0])

        # A recorded end does not bind them either (iteration-10 sign-off): a whole `ended`
        # entry for round 1 on `main`, the host showing 51 MERGED at the round commit and P's
        # own PR 50 still OPEN. That is no end of P's round: the run of Q alone posts and merges
        # nothing, leaves the entry as it is, keeps P in the round hold and Q held, and exits
        # non-zero; the merge step's line and the round's own line each name both PRs.
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
        self.state_of["51"], self.merged_at["51"] = "MERGED", sha
        end = {"round": 1, "head": sha, "base": "main", "date": TODAY}
        self._edit_rec(lambda r: r.update(ended=end))
        self._run((Q,))
        self.assertEqual(self._rec()["ended"], end)
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._merges(P, self.mark) + self._merges("51", self.mark), [],
                         self.err)
        line = self._lines(f"!!! merge: issue_{P} ({other}) was NOT merged", "disagree")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn(repr(other), line[0])
        self.assertIn(repr(PR), line[0])
        self.assertEqual(self.state_of.get(P, "OPEN"), "OPEN")
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()
        said = remark_round.line(self.cfg.bundle(P))
        self.assertIn("is not ended", said)
        self.assertIn(repr(other), said)
        self.assertIn(repr(PR), said)

    def test_m_a_head_the_host_names_by_no_commit_sha_never_ends_the_round(self):
        # The host names the head P merged at by a ref name, not a commit sha. git in the
        # target checkout would read it as a ref of its own (here one that holds the round
        # commit), and an `ended` entry with it could not be read back. So no `ended`: the
        # wave stops before S, and Q is not built.
        ref = f"origin/{BRANCH}"
        self._fresh()
        self.plan[(P, 2)] = f"already:{ref}"
        self._run()
        self.assertEqual(self.merged_at.get(P), ref, self.err)
        self._not_ended()
        line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended", "not a commit sha")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn(repr(ref), line[0])
        self.assertIn("wave 0 did not merge; STOPPING", self.err)
        self.assertEqual(self._merges(S), [], self.err)               # never attempted
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

        with self.subTest("the head the reply step reads"):
            self._published()
            self.head_override[P] = ref
            self.assertNotEqual(self._merge_wave(P, S), 0)
            self.assertEqual(self._mutations(self.mark), [])
            self.assertEqual(self._merges(P, self.mark) + self._merges(S, self.mark), [])
            self.assertIn(repr(ref), self._refused("not a commit sha"))
            self._not_ended()

        with self.subTest("an end that would not read back"):
            # The PR reads MERGED at the reply step, so its threads are not read; a `rounds`
            # that is no round number would go into an `ended` entry no reader takes.
            self._published()
            self._land(P)
            self._edit_rec(lambda r: r.update(rounds="1"))
            self.assertNotEqual(self._merge_wave(P, S), 0)
            self.assertEqual(self._mutations(self.mark), [])
            self.assertNotIn("ended", self._rec())
            line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended",
                               "would not read back")
            self.assertEqual(len(line), 1, self.err)
            self.assertEqual(self._merges(S, self.mark), [], self.err)

    def test_l_a_pr_closed_after_its_merge_was_accepted_never_ends_the_round(self):
        # `gh pr merge` exits 0 (a merge queue takes it) and the PR is then closed, as by a
        # human during the wait: CLOSED is no merge, so the round is not ended, the wave
        # stops before S and Q is not built. The request stays recorded, the ready-mark too.
        self._fresh()

        def close_and_queue() -> str:
            self.state_of[P] = "CLOSED"
            return "queue"

        self.plan[(P, 2)] = close_and_queue
        self._run()
        after = self._round_push()
        self.assertEqual(len(self._merges(P, after)), 1, self.err)
        self._not_ended()
        self.assertEqual(self._rec().get("merge_requested", {}).get("round"), 1, self.err)
        line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended", "reads CLOSED")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn("wave 0 did not merge; STOPPING", self.err)
        self.assertEqual(self._merges(S), [], self.err)
        self.assertEqual(self._undos(P, after), [])
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_l_a_pr_closed_while_a_rerun_waits_for_its_merge_never_ends_the_round(self):
        # A re-run meets a requested merge (`merge_requested`) and waits for it; the PR is
        # closed during that wait. The wait ends on CLOSED, which is no merge: no `ended`,
        # no second `gh pr merge`, no ready-undo, the entry kept, Q not built. The run names
        # Q alone: P is met only before wave 0, and held there ("round").
        sha = self._published()
        entry = {"round": 1, "head": sha, "date": TODAY}

        def queued(r: dict) -> None:
            r["threads"]["T1"]["status"] = f"resolved:{sha}"
            r["threads"]["T2"]["status"] = "declined"
            r["merge_requested"] = entry

        self._edit_rec(queued)
        self.cfg.merge_wait_secs = 30

        def close(_secs) -> None:
            self.state_of[P] = "CLOSED"

        self._run((Q,), patches=[mock.patch.object(merge, "_sleep", close)])
        self.assertEqual(self.state_of.get(P), "CLOSED", self.err)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._undos(P, self.mark), [])
        self.assertEqual(self._mutations(self.mark), [])
        self._not_ended()
        self.assertEqual(self._rec()["merge_requested"], entry)
        line = self._lines(f"!!! merge: issue_{P} ({PR})", "is not ended", "reads CLOSED")
        self.assertEqual(len(line), 1, self.err)
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_f_a_round_driven_at_a_wave_boundary_spends_the_waves_pool(self):
        # F: a round opened at a wave boundary is driven from the waves' pool, and its pass is
        # charged to that pool. One pass per wave makes a pool of two for the two waves: wave
        # 0 spends one and P's round the other, so wave 1 (Q) does not open. P and S merge.
        # (Leg (o) is the other side: a round opened before wave 0 spends no wave's pool.)
        self._fresh()
        self.cfg.max_passes = 1
        self._run()
        self._ended()
        self.assertEqual((self.state_of.get(P), self.state_of.get(S)), ("MERGED", "MERGED"))
        self.assertTrue(self._lines("the run's pass budget is spent (2 pass(es) over 1 wave(s))",
                                    "NOT published"), self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    # -- carried from the iteration-8 sign-off ----------------------------------------------

    def test_u_a_thread_the_host_shows_on_another_pr_is_never_answered(self):
        # Both records name P's PR, but the round's addressed thread is T4, which the host
        # shows on S's PR (P's own T1 is left out of the record). Answering T4 would resolve a
        # thread of S, leave P's T1 open and end P's round: so nothing is posted on any thread,
        # P is not merged, the round does not end, Q stays held, and one line names the thread
        # and both PRs. P is met only before wave 0.
        sha = self._published()
        self.threads[S] = [_thread("T4", "c.py", 2)]
        self._edit_rec(lambda r: r["threads"].update(T4=r["threads"].pop("T1")))
        self._run((Q,))
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._merges(P, self.mark) + self._merges(S, self.mark), [], self.err)
        self.assertEqual(len(self._thread_of("T4")["comments"]), 1)
        self.assertFalse(self._thread_of("T4")["resolved"])
        line = self._refused(f"round commit {sha}", "thread T4")
        self.assertIn(f"the host shows it on {_url(S)}, not on {PR}", line)
        self.assertIn("nothing was posted", line)
        self.assertEqual(self._statuses(), {"T4": "open", "T2": "open"})
        self.assertEqual(self.state_of.get(P, "OPEN"), "OPEN")
        self._not_ended()
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_v_our_suffix_inside_the_viewers_own_comment_is_a_persons_comment(self):
        # Our reply is a comment of the viewer's that ENDS with ` (addressed in <sha>)`. One of
        # the viewer's own (often the operator's login) that holds the suffix mid-text — quoting
        # it — is a person's comment: P is held with no call, never taken as already answered,
        # which would resolve T1 and merge P over the human's open objection.
        sha = self._published()
        said = f"The reply says it was fixed (addressed in {sha}), but line 14 is still wrong"
        self.assertIn(f" (addressed in {sha})", said)
        self.assertFalse(said.endswith(f" (addressed in {sha})"))
        self._thread_of("T1")["comments"].append({
            "body": said, "author": {"__typename": VIEWER[1], "login": VIEWER[0]}})
        self._run((Q,))
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertFalse(self._thread_of("T1")["resolved"])
        line = self._refused("thread T1")
        self.assertIn(f"a comment on it is by {VIEWER[0]} and is neither", line)
        self.assertIn("Answer it and resolve the thread at the PR", line)
        self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})
        self._not_ended()
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_l_a_rerun_that_sees_the_queue_land_keeps_merge_requested_beside_ended(self):
        # D: after a wait across runs `merge_requested` stays beside `ended`. A re-run meets P
        # with the entry, the PR still OPEN, and waits; the queue lands it during that wait
        # (at its first `_sleep`). The round ends with the entry kept, with no second `gh pr
        # merge`, and Q builds.
        sha = self._published()
        entry = {"round": 1, "head": sha, "date": TODAY}

        def queued(r: dict) -> None:
            r["threads"]["T1"]["status"] = f"resolved:{sha}"
            r["threads"]["T2"]["status"] = "declined"
            r["merge_requested"] = entry

        self._edit_rec(queued)
        self.cfg.merge_wait_secs = 30
        slept: list[int] = []

        def land(secs) -> None:
            slept.append(secs)
            if self.state_of.get(P) != "MERGED":
                self._land(P)

        self._run((Q,), patches=[mock.patch.object(merge, "_sleep", land)])
        self.assertEqual(len(slept), 1, self.err)            # it waited, once, and saw it land
        self.assertEqual(self._ended()["head"], sha)
        self.assertEqual(self._rec().get("merge_requested"), entry)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._undos(P, self.mark), [])
        self.assertEqual(self._mutations(self.mark), [])
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.rc, 0, self.err)

    def test_c_the_threads_are_walked_in_thread_id_order(self):
        # C: the step walks the round's threads in thread-id order, whatever order the record
        # keeps them in, and that order decides which thread a failed call leaves for the
        # re-run. T1 and T3 are both addressed and the record lists T3 first; the first resolve
        # fails, so T1 is the one replied on and T3 is left as it was.
        sha = self._published(p_threads=[_thread("T3", "a.py", 14), _thread("T1", "a.py", 12),
                                         _thread("T2", "b.py", 3, "codex-bot")])
        order = ("T3", "T2", "T1")
        self._edit_rec(lambda r: r.update(threads={t: r["threads"][t] for t in order}))
        self.assertEqual(list(self._rec()["threads"]), list(order))
        self.assertEqual([self._rec()["threads"][t]["verdict"] for t in ("T1", "T3")],
                         ["addressed", "addressed"])
        self.resolve_faults = 1
        self.assertNotEqual(self._merge_wave(P), 0)
        self.assertEqual([t for t, _b in self._posted("addPullRequestReviewThreadReply",
                                                        self.mark)], ["T1"], self.err)
        self.assertEqual([t for t, _b in self._posted("resolveReviewThread", self.mark)], ["T1"])
        self.assertEqual(self._statuses(), {"T3": "open", "T2": "open", "T1": f"replied:{sha}"})
        self.assertEqual(self._merges(P, self.mark), [])

    # -- carried from the iteration-9 sign-off ----------------------------------------------

    def test_q_an_ended_round_counts_only_for_a_dependent_on_its_base(self):
        # D: an ended round counts only on the base it ended on. P's brief, and the whole
        # `ended` entry its round left, say `release`, its PR reads MERGED, and its publish.json
        # says `main`. Q builds on `main`, so P's end does not count there: Q stays held, with
        # no merge of P and no call on any thread, and its hold names both bases.
        sha = self._published()
        self._land(P)
        self.assertTrue(self.fx._ancestor(sha, self.merged_at[P]))
        entry = {"round": 1, "head": self.merged_at[P], "base": "release", "date": TODAY}
        self._edit_rec(lambda r: r.update(ended=entry))
        bp = self.cfg.bundle(P) / "brief.md"
        bp.write_text(bp.read_text(encoding="utf-8").replace("@ main", "@ release"),
                      encoding="utf-8")
        self.assertEqual(self._pub(P)["base"], "main")
        self._run((Q,))
        self.assertEqual(self._rec()["ended"], entry)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertTrue(self._lines(f"merged: {P}'s remark round ended with its PR merged into "
                                    "release, not main"), self.err)
        held = self._lines(f"flow: issue_{Q} held", f"issue_{P}: its remark round ended with its "
                           "PR merged into release, not main")
        self.assertEqual(len(held), 1, self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    def test_u_a_thread_the_host_shows_on_a_pr_with_an_empty_url_is_never_answered(self):
        # C: a thread is this round's to answer only on the PR both records name. A read that
        # names the thread's PR by "" is another PR all the same: nothing is posted, P is not
        # merged, the round does not end, Q stays held, and one line names the thread.
        sha = self._published()
        self.thread_pr["T1"] = ""
        self._run((Q,))
        self.assertEqual(self._mutations(self.mark), [], self.err)
        self.assertEqual(self._merges(P, self.mark), [], self.err)
        self.assertFalse(self._thread_of("T1")["resolved"])
        line = self._refused(f"round commit {sha}", "thread T1")
        self.assertIn(f"the host shows it on a PR with an empty URL, not on {PR}", line)
        self.assertIn("nothing was posted", line)
        self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})
        self.assertEqual(self.state_of.get(P, "OPEN"), "OPEN")
        self._not_ended()
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()

    # -- carried from the iteration-10 sign-off ---------------------------------------------

    def test_e_a_patch_diff_that_cannot_be_read_is_no_empty_no_change_delta(self):
        # E: a round that changed nothing recorded the hash of an empty patch.diff. One that
        # cannot be read now (a directory, or a file with no read permission) is not that
        # empty delta: P is not marked for it, so no run takes P, nothing is posted, readied or
        # merged, and Q stays held, though the bot has lifted its review and nothing else holds
        # P. With the empty file back, the run takes P, merges it, ends the round and builds Q.
        def as_dir(f: Path) -> None:
            f.unlink()
            f.mkdir()

        for what, change in (("a directory", as_dir),
                             ("no read permission", lambda f: f.chmod(0))):
            with self.subTest(what):
                if what.startswith("no read") and hasattr(os, "geteuid") and os.geteuid() == 0:
                    self.skipTest("root reads a file whatever its mode")
                self._no_change()
                f = self.cfg.bundle(P) / "patch.diff"
                change(f)
                self.cr[P] = False
                self._run((Q,))
                self.assertEqual(self._merges(P, self.mark), [], self.err)
                self.assertEqual(self._pr_calls("ready", P, self.mark), [], self.err)
                self.assertEqual(self._mutations(self.mark), [])
                self.assertEqual(len(self._lines(f"flow: issue_{Q} held", f"issue_{P}")), 1,
                                 self.err)
                self._not_ended()
                self.assertNotEqual(self.rc, 0)
                self._q_not_built()

                if f.is_dir():
                    f.rmdir()
                else:
                    f.chmod(0o644)
                f.write_bytes(b"")
                self._run((Q,))
                self.assertEqual(len(self._merges(P, self.mark)), 1, self.err)
                self.assertEqual(self._ended()["head"], self._rec()["pinned_head"])
                self.assertTrue(self._built(Q), self.err)
                self.assertEqual(self.rc, 0, self.err)

    def test_q_an_ended_no_change_round_counts_only_in_its_own_repo(self):
        # D: an ended round's PR is read, never its patch.diff, which for a round that changed
        # nothing is empty and no close/no-fix. P's round ends on org/repo @ main and Q, on
        # org/repo @ main too, builds; R, on org/b @ main (a checkout it could be built in),
        # stays held: P's PR merged into org/repo, never into org/b.
        R = "65"
        self._no_change()
        self.cr[P] = False
        self._run((Q,))
        end = self._ended()
        self.assertTrue(self._built(Q), self.err)
        self.assertEqual(self.rc, 0, self.err)

        self.cfg.repo_checkouts["org/b"] = str(self.fx.primary)
        self.first_edits[R] = {"e.py": {6: "e line 6 - R"}}
        sb._brief(self.cfg.bundle(R), extra=f"- **Depends on:** {P}\n")
        bp = self.cfg.bundle(R) / "brief.md"
        bp.write_text(bp.read_text(encoding="utf-8").replace("org/repo @ main", "org/b @ main"),
                      encoding="utf-8")
        self._run((R,))
        self.assertEqual(self._rec()["ended"], end)
        self.assertEqual([c for c in self.calls[self.mark:] if c[:3] == ["gh", "pr", "merge"]],
                         [], self.err)
        self.assertTrue(self._lines(f"merged: {P}'s PR ({PR}) merged, but into org/repo @ main; "
                                    "treating as not merged into org/b @ main"), self.err)
        held = self._lines(f"flow: issue_{R} held", f"issue_{P} not merged into main (org/b)")
        self.assertEqual(len(held), 1, self.err)
        self.assertFalse(self._built(R), self.err)
        self.assertNotEqual(self.results.get(R), state.COMPLETE)
        self.assertNotEqual(self.rc, 0)

    def test_b_a_pr_url_with_no_host_is_refused_with_nothing_posted(self):
        # B: both records name P's PR by a URL with no host in it (here no scheme, so none can
        # be read from it), and the host answers for that URL, the threads' reads included. The
        # reply step has no host to send its `gh api graphql` calls to, so it refuses before
        # any of them: nothing is posted, no merge is asked for, the round does not end, P is in
        # the run's round hold, and Q stays held.
        self._published()
        bare = f"example.test/pull/{P}"
        self._edit_rec(lambda r: r.update(pr_url=bare))
        self._edit_pub(lambda r: r.update(pr_url=bare))
        self.thread_pr = {"T1": bare, "T2": bare}
        self._run((Q,))
        self.assertEqual([c for c in self.calls[self.mark:] if c[:3] == ["gh", "api", "graphql"]],
                         [], self.err)
        self.assertEqual([c for c in self.calls[self.mark:] if c[:3] == ["gh", "pr", "merge"]],
                         [], self.err)
        line = self._lines(f"!!! merge: issue_{P} ({bare}) was NOT merged — remark round 1",
                           "its PR URL names no host to reply on")
        self.assertEqual(len(line), 1, self.err)
        self.assertIn("nothing was posted", line[0])
        self.assertEqual(self._statuses(), {"T1": "open", "T2": "open"})
        self._not_ended()
        self.assertEqual(self.holds.get(P), "round", self.err)
        self.assertNotEqual(self.rc, 0)
        self._q_not_built()


if __name__ == "__main__":
    unittest.main()
