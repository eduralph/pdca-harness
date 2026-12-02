"""Under `[driver].wave_mode = "none"`, publish records the open PR a failed `gh pr create`
leaves on the branch it pushed (#928).

An iterated bundle whose earlier attempt's draft PR is still open: publish force-pushes the
rebuild to the same branch, which updates that PR, and `gh pr create` then refuses a second PR
from that head. Before #928 the record named no PR, publish returned 1, and every `pdca flow`
held the bundle on no PR (#926) until the operator put that PR's URL in publish.json by hand.
Now, under "none" only, a failed create, whatever failed, is followed by ONE `gh pr list --head
<branch> --state open --limit 100`. The PR is recorded when exactly one row has that head name,
the owner publish put into `--head` and the base publish passed to `--base`, and a non-empty
string url, in a list shorter than 100 rows. Publish then ends as a create that succeeded ends
(the same record, rc 0, the success tail, `record.after_publish`), after two stderr lines: the
PR now holds the pushed branch, and its title and body may come from an earlier attempt, with the
`gh pr edit` command that updates them, printed and never run. Every other answer (no such row
or two of them, another base or owner, a list that may be cut short, output of another shape or
that does not parse, a `gh pr list` that exits non-zero or raises) is no PR: the record written
with an empty `pr_url`, today's FAILED banner, rc 1. Stack and merge mode never look.

Real git, so every publish really pushes: a bare `origin` and a primary checkout, the
`StackFoldGit` fixture of tests/test_integrate_stack_bases.py, loaded by path. `gh` is a stub in
front of `subprocess.run` that keeps the open PRs and, as GitHub does, opens no second PR from a
head into the same base. Its `gh pr list` matches the bare head name only (#58) and gives the
fields `--json` asks for, at most `--limit` rows; a case that needs another answer sets the
list's output outright. The run-level case drives `pdca flow` (`cli._flow`, one
`flow.flow_ids` run) with only the build, the sign-off and the texts pre-pass stubbed.

Only modules are imported (never a symbol the fix adds), so with the production change reverted
these cases still load and run, and the adoption cases fail.
    cd template && PYTHONPATH=src python3 -m unittest tests.test_publish_none_adopt_pr
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import shlex
import subprocess
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pdca_harness import cli, driver, flow, leaves, merge, merged, publish, record, state

_SPEC = importlib.util.spec_from_file_location(
    "stack_bases_fixture", Path(__file__).with_name("test_integrate_stack_bases.py"))
sb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sb)

TODAY = "2026-12-02"
REPO = "org/repo"
#: The lookup's arguments after its bare `--head <branch>` (the form `_publish_stacked` uses).
_LIST_TAIL = ["--state", "open", "--limit", "100",
              "--json", "url,number,headRefName,headRepositoryOwner,baseRefName"]
#: Words of publish's FAILED banner, which #928 leaves as it is.
_FAILED = "`gh pr create` FAILED — no draft PR was opened"
_NOT_DONE = "This is NOT done"
#: #926's hold line, and `flow._publish_bundle`'s line for a publish that returned non-zero.
_NO_PR = "is on no PR against its target"
_NOT_COMPLETE = "publish did not complete"
#: `gh pr create` failing for another reason than an open PR from the head into the base.
_GRAPHQL = "GraphQL: something went wrong (createPullRequest)"


class NoneModeAdoptsTheOpenPr(unittest.TestCase):

    def setUp(self) -> None:
        self.fx = sb.StackFoldGit()          # the fixture's real-git setUp/tearDown and helpers
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.cfg = self.fx.cfg
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
        self.cfg.wave_mode = "none"
        # The owner publish puts into `--head`, read off origin's URL: the fixture's temporary
        # directory, so not the repo spec's "org", and the owner match is not the fallback's.
        self.owner = publish._fork_owner(self.fx.primary, "origin")
        self.assertNotIn(self.owner, ("", "org"))
        self.files: dict[str, dict[str, str]] = {}   # id → the files its build adds
        self.prs: dict[tuple[str, str], dict] = {}   # (head, base) → that open PR on the host
        self.create_err: str | None = None           # `gh pr create` fails, saying this…
        self.open_anyway = False                     # …though the host opened the PR
        self.create_raises: BaseException | None = None
        self.list_answer: tuple[int, str, str] | BaseException | None = None   # set outright
        self.gh_calls: list[list[str]] = []
        self.pushes: list[list[str]] = []            # every `git … push` run
        self._real_run = subprocess.run

    # -- the host --------------------------------------------------------------------------

    def _gh(self, args, *a, **kw):
        """`gh` as the host answers it; anything else runs for real, each `git … push`
        recorded."""
        if isinstance(args, list) and args[:1] == ["git"] and "push" in args:
            self.pushes.append(list(args))
        if not (isinstance(args, list) and args[:1] == ["gh"]):
            return self._real_run(args, *a, **kw)
        self.gh_calls.append(list(args))
        if args[1:3] == ["pr", "create"]:
            return self._create(args)
        if args[1:3] == ["pr", "list"]:
            return self._list(args)
        return subprocess.CompletedProcess(args, 0, json.dumps({"state": "OPEN"}), "")

    def _open(self, head: str, base: str, owner: str) -> dict:
        """A draft PR from ``owner``'s ``head`` into ``base``, now open on the host."""
        n = 100 + len(self.prs)
        pr = self.prs[head, base] = {
            "url": f"https://example.test/{REPO}/pull/{n}", "number": n, "headRefName": head,
            "headRepositoryOwner": {"login": owner}, "baseRefName": base, "isDraft": True,
            "reviewDecision": ""}
        return pr

    def _create(self, args: list[str]) -> subprocess.CompletedProcess:
        """`gh pr create`: raises or fails as set; else refuses a second PR from the head into
        the base as GitHub does, naming the open one; else opens it (stdout: its url)."""
        if self.create_raises is not None:
            raise self.create_raises
        label = args[args.index("--head") + 1]
        owner, _, head = label.rpartition(":")
        base = args[args.index("--base") + 1]
        if self.create_err is not None:
            if self.open_anyway:
                self._open(head, base, owner)
            return subprocess.CompletedProcess(args, 1, "", self.create_err)
        if (head, base) in self.prs:
            return subprocess.CompletedProcess(
                args, 1, "", f'a pull request for branch "{label}" into branch "{base}" '
                             f'already exists:\n{self.prs[head, base]["url"]}\n')
        return subprocess.CompletedProcess(args, 0, self._open(head, base, owner)["url"] + "\n",
                                           "")

    def _list(self, args: list[str]) -> subprocess.CompletedProcess:
        """`gh pr list --head <name> --state open --json <fields> [--limit N]`: the open PRs
        whose head NAME is ``<name>`` (an `owner:branch` form matches nothing, #58), with the
        fields asked for, at most N rows (gh's default 30); or the answer set outright."""
        if isinstance(self.list_answer, BaseException):
            raise self.list_answer
        if self.list_answer is not None:
            return subprocess.CompletedProcess(args, *self.list_answer)
        name = args[args.index("--head") + 1]
        fields = args[args.index("--json") + 1].split(",")
        limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 30
        rows = [{f: pr[f] for f in fields if f in pr}
                for (head, _base), pr in self.prs.items() if head == name]
        return subprocess.CompletedProcess(args, 0, json.dumps(rows[:limit]), "")

    def _answer(self, rows: list) -> None:
        """The next `gh pr list` exits 0 printing ``rows``."""
        self.list_answer = (0, json.dumps(rows), "")

    def _row(self, branch: str, *, base: str = "main", owner: str | None = None,
             url: object = f"https://example.test/{REPO}/pull/7") -> dict:
        """A `gh pr list` row with the fields publish asks for: from ``owner``'s (by default
        publish's own owner's) ``branch`` into ``base``."""
        return {"url": url, "number": 7, "headRefName": branch,
                "headRepositoryOwner": {"login": self.owner if owner is None else owner},
                "baseRefName": base}

    # -- bundles ---------------------------------------------------------------------------

    def _plan(self, iid: str, files: dict[str, str], *, base: str = "main") -> Path:
        """A briefed bundle for ``org/repo @ <base>`` whose build adds ``files``."""
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "brief.md").write_text(
            f"- **Slug:** fix\n- **Repo + branch target:** {REPO} @ {base}\n", encoding="utf-8")
        self.files[iid] = files
        return d

    def _build(self, d: Path) -> Path:
        """What Do and sign-off leave for an accepted bundle: its patch, its two publish
        texts, the accept."""
        iid = d.name.removeprefix("issue_")
        (d / "patch.diff").write_text("".join(sb._new_file_patch(name, text)
                                              for name, text in self.files[iid].items()),
                                      encoding="utf-8")
        (d / publish.COMMIT_MSG).write_text(f"Fix {iid}\n\nFixes #1\n", encoding="utf-8")
        (d / publish.PR_BODY).write_text(f"Fixes {iid}.\n\nFixes #1\n", encoding="utf-8")
        sb._accept(d)
        return d

    def _accepted(self, iid: str) -> Path:
        """An accepted bundle, never published."""
        return self._build(self._plan(iid, {f"{iid.lower()}.txt": "first"}))

    def _iterate(self, iid: str, files: dict[str, str]) -> None:
        """`signoff --iterate-do` on an accepted bundle, as the driver applies it: the attempt
        archived, the bundle PLANNED again, its publish.json kept. The rebuild adds ``files``."""
        d = self.cfg.bundle(iid)
        driver._archive_iteration(d, driver._next_iteration_no(d), include_brief=False)
        self.assertEqual(state.state(d), state.PLANNED)
        self.assertTrue((d / "publish.json").exists())
        self.files[iid] = files

    def _rebuilt(self, iid: str) -> tuple[Path, dict]:
        """The repro: ``iid`` published (its draft PR opened on the host, no lookup made),
        then iterated, rebuilt and accepted again, not published yet. Returns the bundle and
        the record its earlier attempt left, which names that PR for the earlier patch."""
        d = self._accepted(iid)
        self.assertEqual(self._publish(iid), 0, self.err)
        self.assertEqual(self._lookups(), [], self.gh_calls)   # a create that worked: none
        old = self._record(iid)
        self.assertTrue(old["pr_url"], old)
        self._iterate(iid, {f"{iid.lower()}2.txt": "rebuilt"})
        self._build(d)
        self.assertNotEqual(merged.patch_hash(d), old[merged.PATCH_DIGEST])
        return d, old

    def _record(self, iid: str) -> dict:
        return json.loads((self.cfg.bundle(iid) / "publish.json").read_text(encoding="utf-8"))

    # -- drivers ---------------------------------------------------------------------------

    def _stubs(self, stack: ExitStack) -> None:
        stack.enter_context(mock.patch.object(subprocess, "run", self._gh))
        stack.enter_context(mock.patch.object(publish, "_warn_if_squash_only",
                                              lambda *a, **k: None))

    def _publish(self, iid: str) -> int:
        """A real `pdca publish <iid>` (`cli.py`'s publish command calls exactly this), `gh`
        stubbed and the publisher leaf refused. ``self.out`` / ``self.err`` are its stdout and
        stderr, ``self.after`` how often it called `record.after_publish` (which still runs)."""
        self.gh_calls.clear()
        self.pushes.clear()
        out, err = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            after = stack.enter_context(mock.patch.object(
                record, "after_publish", wraps=record.after_publish))
            stack.enter_context(mock.patch.object(
                leaves, "run_publish", side_effect=AssertionError("publisher leaf started")))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            rc = publish.publish(self.cfg, iid, by="T", today=TODAY)
        self.out, self.err, self.after = out.getvalue(), err.getvalue(), after.call_count
        return rc

    def _drive_wave(self, cfg, wave: list[Path], **_kw) -> int:
        """The build and sign-off of a wave: each bundle built and accepted."""
        for d in wave:
            self._build(d)
        return 1

    def _flow(self, ids: list[str]) -> int:
        """One `pdca flow <ids…>`, Act off, through `cli._flow`, which drives them in ONE
        `flow.flow_ids` run; returns the run's exit code. ``self.holds`` is the holds map that
        run filled, ``self.err`` its stderr."""
        args = SimpleNamespace(issue_ids=list(ids), from_csv=None, from_briefs=None,
                               no_publish=False, no_act=True, by="T", lanes=None)
        seen: list[dict[str, str]] = []
        real_ids = flow.flow_ids

        def ids_spy(*a, **k):
            seen.append(k["holds"])
            return real_ids(*a, **k)

        self.gh_calls.clear()
        self.pushes.clear()
        out, err = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(mock.patch.object(leaves, "do_plan_batch",
                                                  lambda *a, **k: None))
            stack.enter_context(mock.patch.object(flow, "_drive_wave", self._drive_wave))
            stack.enter_context(mock.patch.object(publish, "draft_texts",
                                                  lambda *a, **k: True))
            stack.enter_context(mock.patch.object(flow, "flow_ids", ids_spy))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            rc = cli._flow(self.cfg, args)
        self.out, self.err = out.getvalue(), err.getvalue()
        self.assertEqual(len(seen), 1, self.err)
        self.holds = dict(seen[0])
        self.assertNotIn("Traceback", self.err)
        return rc

    # -- assertions ------------------------------------------------------------------------

    def _lookups(self) -> list[list[str]]:
        return [c for c in self.gh_calls if c[1:3] == ["pr", "list"]]

    def _line(self, *parts: str) -> str:
        """The one stderr line that holds every one of ``parts``."""
        lines = [x for x in self.err.splitlines() if all(p in x for p in parts)]
        self.assertEqual(len(lines), 1, (parts, self.err))
        return lines[0]

    def _assert_adopted(self, d: Path, url: str, create_said: str) -> None:
        """Publish ended as a create that succeeded ends, with ``url`` as its PR: the record
        such a create writes, for the patch this publish pushed; `record.after_publish` once;
        the success tail. On stderr, gh's own ``create_said`` first, then the line naming the
        PR and the one with the `gh pr edit` command, which is never run; no FAILED banner. The
        lookup was the one `gh pr list` of the bare branch name, asking for no draft or review
        state."""
        iid = d.name.removeprefix("issue_")
        branch = f"fix/{iid}-fix"
        self.assertEqual(self._record(iid), {
            "mode": "new-pr", "branch": branch, "pr_url": url, "base": "main", "repo": REPO,
            "by": "T", "date": TODAY, "id_pending": False,
            merged.PATCH_DIGEST: merged.patch_hash(d), "cut_from": self.fx._tip("main")})
        self.assertEqual(self.after, 1)
        self.assertIn(f"\nDraft PR prepared on {REPO} ({branch} → main).\n"
                      f"  {url}\n  watch CI:  gh pr checks {url} --watch\n", self.out)
        self.assertIn("  STOP: review CI, then mark it ready / merge yourself — the human's "
                      "step.", self.out)
        held = self._line(url, f"from {branch} into main", "holds the pushed branch")
        edit = shlex.join(["gh", "pr", "edit", url, "--title", f"Fix {iid}",
                           "--body-file", str((d / publish.PR_BODY).resolve())])
        again = self._line("earlier attempt", edit)
        self.assertLess(self.err.index(create_said), self.err.index(held))
        self.assertLess(self.err.index(held), self.err.index(again))
        self.assertNotIn(_FAILED, self.err)
        self.assertNotIn(_NOT_DONE, self.err)
        self.assertEqual(self._lookups(),
                         [["gh", "pr", "list", "--repo", REPO, "--head", branch, *_LIST_TAIL]])
        self.assertEqual([c for c in self.gh_calls if c[1:3] == ["pr", "edit"]], [])

    def _assert_no_pr(self, d: Path, create_said: str) -> None:
        """Publish's outcome with no PR, as before #928 (its rc 1 is the caller's to check):
        the record written for the patch it pushed, with an empty `pr_url`; gh's own
        ``create_said``, then today's FAILED banner with none mode's hand step; no
        `record.after_publish`, no success tail, no `gh pr edit` line, no traceback."""
        iid = d.name.removeprefix("issue_")
        rec = self._record(iid)
        self.assertEqual(rec["pr_url"], "", rec)
        self.assertEqual(rec[merged.PATCH_DIGEST], merged.patch_hash(d), rec)
        for words in (_FAILED, _NOT_DONE, f"Re-run `pdca publish {iid}`",
                      f"If a PR from {rec['branch']} into main is already open"):
            self.assertIn(words, self.err)
        self.assertLess(self.err.index(create_said), self.err.index(_FAILED))
        self.assertEqual(self.after, 0)
        self.assertNotIn("Draft PR prepared", self.out)
        self.assertNotIn("gh pr edit", self.err)
        self.assertNotIn("Traceback", self.err)

    # -- (a) the rebuilt bundle's open PR is recorded --------------------------------------

    def test_a_the_earlier_attempt_s_open_pr_is_recorded_and_publish_returns_0(self):
        d, old = self._rebuilt("A")
        url, branch = old["pr_url"], old["branch"]
        self.assertEqual(self._publish("A"), 0, self.err)
        refusal = (f'a pull request for branch "{self.owner}:{branch}" into branch "main" '
                   f"already exists:\n{url}\n")
        self._assert_adopted(d, url, refusal)
        self.assertEqual(len(self.prs), 1, self.prs)                 # no second PR
        # (f) The push is the one every mode makes (publish.py:344 on the base), and the PR's
        # branch holds the rebuild.
        self.assertEqual(self.pushes, [["git", "-C", str(self.fx.primary.resolve()), "push",
                                        "--force-with-lease", "-u", "origin", branch]])
        self.assertEqual(self.fx._show(f"refs/heads/{branch}", "a2.txt"), "rebuilt\n")

    def test_a_a_pr_marked_ready_and_approved_is_recorded_all_the_same(self):
        d, old = self._rebuilt("R")
        self.prs[old["branch"], "main"].update(isDraft=False, reviewDecision="APPROVED")
        self.assertEqual(self._publish("R"), 0, self.err)
        self._assert_adopted(d, old["pr_url"], "already exists")

    def test_a_a_flow_run_over_the_iterated_bundle_exits_0_and_holds_nothing(self):
        self._plan("F", {"f.txt": "first"})
        self.assertEqual(self._flow(["F"]), 0, self.err)          # its draft PR opens
        old = self._record("F")
        self.assertTrue(old["pr_url"], old)
        self._iterate("F", {"f2.txt": "rebuilt"})
        rc = self._flow(["F"])
        self.assertIn(f"already exists:\n{old['pr_url']}", self.err)   # gh opened no second
        self.assertNotIn(_NOT_COMPLETE, self.err)
        self.assertNotIn(_NO_PR, self.err)
        self.assertNotIn(_FAILED, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(rc, 0, self.err)
        rec = self._record("F")
        self.assertEqual(rec["pr_url"], old["pr_url"], rec)
        self.assertEqual(rec[merged.PATCH_DIGEST], merged.patch_hash(self.cfg.bundle("F")))
        self.assertEqual(self.fx._show(f"refs/heads/{rec['branch']}", "f2.txt"), "rebuilt\n")

    # -- (b) another base; (b2) why create failed does not matter; (b3) the same-base row;
    # -- (b4) another owner ---------------------------------------------------------------

    def test_b_the_branch_s_pr_into_another_base_is_not_recorded(self):
        # The brief targeted `release` and its PR opened there; it now targets `main`. GitHub
        # would open a second PR into `main`, so create fails here for another reason.
        sb._git(self.fx.primary, "push", "-q", "origin", "main:release")
        d = self._build(self._plan("B", {"b.txt": "first"}, base="release"))
        self.assertEqual(self._publish("B"), 0, self.err)
        self._iterate("B", {"b2.txt": "rebuilt"})
        self._build(self._plan("B", {"b2.txt": "rebuilt"}))       # retargeted at `main`
        self.create_err = _GRAPHQL
        self.assertEqual(self._publish("B"), 1, self.err)
        self.assertEqual(list(self.prs), [("fix/B-fix", "release")])
        self._assert_no_pr(d, _GRAPHQL)
        # The banner is today's, byte for byte, its hand step included.
        self.assertIn(
            "\n!!! publish: branch fix/B-fix is pushed to origin, but `gh pr create` FAILED — "
            "no draft PR was opened.\n    Re-run `pdca publish B`. If a PR from fix/B-fix into "
            "main is already open (`gh pr create` opens no second one), put that PR's URL in "
            f"{d / 'publish.json'}'s `pr_url`: until then `pdca flow` holds issue_B as on no "
            "PR. This is NOT done.\n", self.err)
        # …and #926's hold still applies to it.
        self.assertIn("its record names no PR", flow._no_pr(self.cfg, d, pushed={d.name}))

    def test_b2_a_create_that_fails_with_a_502_after_the_host_opened_the_pr_records_it(self):
        d = self._accepted("B2")
        self.create_err = "HTTP 502: Bad Gateway (https://api.github.com/graphql)"
        self.open_anyway = True
        self.assertEqual(self._publish("B2"), 0, self.err)
        self._assert_adopted(d, self.prs["fix/B2-fix", "main"]["url"], self.create_err)

    def test_b3_beside_a_pr_into_another_base_the_one_into_the_base_is_recorded(self):
        d, old = self._rebuilt("B3")
        self._answer([self._row("fix/B3-fix", base="release",
                                url=f"https://example.test/{REPO}/pull/9"),
                      self._row("fix/B3-fix", url=old["pr_url"])])
        self.assertEqual(self._publish("B3"), 0, self.err)
        self._assert_adopted(d, old["pr_url"], "already exists")

    def test_b4_a_same_named_branch_of_another_owner_is_not_recorded(self):
        # A fork's PR from a branch of the same name into the same base: gh's `--head`
        # matches the name only, so it is listed. Create fails for another reason.
        d = self._accepted("B4")
        self._open("fix/B4-fix", "main", "someone-else")
        self.create_err = _GRAPHQL
        self.assertEqual(self._publish("B4"), 1, self.err)
        self._assert_no_pr(d, _GRAPHQL)

    # -- (c) any other answer; (c2) a list that may be cut short ---------------------------

    def test_c_no_row_two_rows_a_bad_url_another_shape_or_no_json_is_no_pr(self):
        d = self._accepted("C")
        self.create_err = _GRAPHQL
        row = self._row("fix/C-fix")
        answers = {
            "no row": [],
            "two matching rows": [row, {**row, "url": row["url"] + "0", "number": 70}],
            "a matching row whose url is empty": [{**row, "url": ""}],
            "a matching row whose url is blank": [{**row, "url": "  "}],
            "a matching row whose url is null": [{**row, "url": None}],
            "a matching row whose url is a number": [{**row, "url": 7}],
            "a matching row whose url is a list": [{**row, "url": [row["url"]]}],
            "an object, not a list": row,
            "a list of strings": [row["url"]],
            "a matching row beside a string": [row, "x"],
            "a matching row whose owner is a string": [{**row, "headRepositoryOwner": self.owner}],
            "null": None,
            **{f"a matching row with no {field}": [{k: v for k, v in row.items() if k != field}]
               for field in row},
        }
        unparsed = {"output that does not parse": "not json", "no output": "",
                    "output cut short": json.dumps([row])[:-1],
                    "nesting too deep to parse": "[" * 100_000 + "]" * 100_000}
        for what, stdout in ({k: json.dumps(v) for k, v in answers.items()} | unparsed).items():
            with self.subTest(what):
                (d / "publish.json").unlink(missing_ok=True)
                self.list_answer = (0, stdout, "")
                self.assertEqual(self._publish("C"), 1, self.err)
                self._assert_no_pr(d, _GRAPHQL)

    def test_c2_a_list_as_long_as_its_limit_may_be_cut_short_so_names_no_pr(self):
        # Forks with a branch of the same name: gh lists them all, up to `--limit`.
        d = self._accepted("C2")
        self.create_err = _GRAPHQL
        forks = [self._row("fix/C2-fix", owner=f"fork{n}",
                           url=f"https://example.test/{REPO}/pull/{n}") for n in range(99)]
        self._answer(forks + [self._row("fix/C2-fix")])            # 100 rows, one of them ours
        self.assertEqual(self._publish("C2"), 1, self.err)
        self._assert_no_pr(d, _GRAPHQL)

    def test_c2_one_row_short_of_the_limit_the_matching_row_is_recorded(self):
        d = self._accepted("C3")
        self.create_err = _GRAPHQL
        forks = [self._row("fix/C3-fix", owner=f"fork{n}",
                           url=f"https://example.test/{REPO}/pull/{n}") for n in range(98)]
        mine = self._row("fix/C3-fix", url=f"https://example.test/{REPO}/pull/500")
        self._answer(forks + [mine])                                # 99 rows
        self.assertEqual(self._publish("C3"), 0, self.err)
        self._assert_adopted(d, mine["url"], _GRAPHQL)

    # -- (d) a lookup that cannot answer ---------------------------------------------------

    _GONE = FileNotFoundError(2, "No such file or directory", "gh")
    #: (case, what `gh pr create` raises, the list's answer, what the list's failure prints)
    _UNANSWERED = (
        ("gh is missing: create and list both raise", _GONE, _GONE,
         f"FileNotFoundError: {_GONE}"),
        ("the list exits non-zero", None, (1, "", "HTTP 502: Bad Gateway (pr list)\n"),
         "HTTP 502: Bad Gateway (pr list)"),
        ("the list raises", None, RuntimeError("gh exploded"), "RuntimeError: gh exploded"))

    def _unanswered(self, iid: str, create_raises, list_answer) -> tuple[Path, str]:
        """Publish ``iid`` with create failing (raising ``create_raises``, else saying
        `_GRAPHQL`) and the list answering ``list_answer``; returns the bundle and what create
        printed."""
        d = self.cfg.bundle(iid)
        (d / "publish.json").unlink(missing_ok=True)
        self.create_raises, self.list_answer = create_raises, list_answer
        self.create_err = None if create_raises else _GRAPHQL
        self.assertEqual(self._publish(iid), 1, self.err)
        said = f"{type(create_raises).__name__}: {create_raises}" if create_raises else _GRAPHQL
        return d, said

    def test_d_a_lookup_that_raises_or_exits_non_zero_still_leaves_the_record(self):
        # The branch is pushed: losing the record write after the push is the #632 failure.
        self._accepted("D")
        for what, create_raises, list_answer, _printed in self._UNANSWERED:
            with self.subTest(what):
                d, said = self._unanswered("D", create_raises, list_answer)
                self._assert_no_pr(d, said)

    def test_d_the_lookup_s_own_failure_is_printed_before_the_banner(self):
        self._accepted("D2")
        for what, create_raises, list_answer, printed in self._UNANSWERED:
            with self.subTest(what):
                _d, said = self._unanswered("D2", create_raises, list_answer)
                self.assertEqual(len(self._lookups()), 1, self.gh_calls)
                # gh pr create's own stderr first, then the list's, then the banner.
                first = self.err.index(said)
                self.assertLess(first, self.err.rindex(printed), self.err)
                self.assertLess(self.err.rindex(printed), self.err.index(_FAILED), self.err)

    # -- (e) stack and merge mode never look -----------------------------------------------

    def test_e_under_stack_and_merge_a_failed_create_records_no_pr_and_never_looks(self):
        for mode, iid in (("stack", "ES"), ("merge", "EM")):
            with self.subTest(mode=mode):
                self.cfg.wave_mode = mode
                d, _old = self._rebuilt(iid)
                self.assertEqual(self._publish(iid), 1, self.err)
                self.assertEqual(self._lookups(), [], self.gh_calls)
                rec = self._record(iid)
                self.assertEqual(rec["pr_url"], "", rec)
                self.assertEqual(rec[merged.PATCH_DIGEST], merged.patch_hash(d), rec)
                for words in (_FAILED, _NOT_DONE, f"re-run `pdca publish {iid}`"):
                    self.assertIn(words, self.err)
                self.assertNotIn("gh pr edit", self.err)
                self.assertEqual(self.after, 0)
        # Merge mode readies and merges a recorded PR unattended (`merge._merge_one`); with no
        # PR on the record it refuses that bundle, as before.
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = merge._merge_one(self.cfg, self.cfg.bundle("EM"), dry_run=True,
                                  method="merge", fetched=set())
        self.assertEqual(rc, 1)
        self.assertIn("has no recorded PR", err.getvalue())


if __name__ == "__main__":
    unittest.main()
