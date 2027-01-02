"""Architecture measures over an Act review window (issue #1229; stdlib unittest, offline).

Real git: a bare `origin`, a checkout that is never fetched by hand, and a second clone that
merges pull requests into `main` with fixed commit dates. `gh` is a script on PATH that answers
for the commits a test gives it. Each test reads what a review prints, appends or records.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import act, act_measures, cli, leaves, signoff
from pdca_harness.config import Config, LeafConfig

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
BASE = "checks/baseline.json"
EDGES = {"name": "upward imports", "target": "org/repo@main", "file": BASE,
         "key": "upward", "worse": "higher"}
LINES = {"name": "lines of big.py", "target": "org/repo@main", "file": BASE,
         "key": ["steps", "3 (#7)", "now"], "worse": "higher"}

_GH = """#!/bin/sh
# gh api repos/<repo>/commits/<sha>/pulls
echo "$@" >> "$GH_DIR/calls"
f="$GH_DIR/$(echo "$2" | sed 's:.*/commits/::; s:/pulls$::')"
[ -f "$f" ] && cat "$f" || { echo "HTTP 404" >&2; exit 1; }
"""


class Measures(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work, self.primary = self.tmp / "work", self.tmp / "repo"
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.work)], check=True)
        for k, v in (("user.email", "t@example.com"), ("user.name", "Tester"),
                     ("commit.gpgsign", "false")):
            self.git("config", k, v)
        self.git("remote", "add", "origin", str(origin))
        self.first = self.commit("2026-07-01", upward=["a -> b"], lines=100)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.primary)], check=True)
        self.cfg = Config(
            root=self.tmp / "inst", bundle_root=self.tmp / "inst" / "results",
            process_dir=self.tmp / "inst" / "process", templates_dir=TEMPLATES,
            default_branch="main", tracker_system="github", tracker_url="",
            issue_id_example="1", builder=LeafConfig(mode="stub"),
            reviewer=LeafConfig(mode="stub"), act=LeafConfig(mode="stub"), act_cadence=1,
            base_remote="origin", repo_checkouts={"org/repo": str(self.primary)}, act_measures=[EDGES, LINES])
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        self.gh = self.tmp / "gh"
        self.gh.mkdir()
        (bin_ / "gh").write_text(_GH, encoding="utf-8")
        (bin_ / "gh").chmod(0o755)
        env = mock.patch.dict(os.environ, {"PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}",
                                           "GH_DIR": str(self.gh)})
        env.start()
        self.addCleanup(env.stop)

    # -- the target repository
    def git(self, *args: str, repo: Path | None = None, date: str = "") -> str:
        at = date if "T" in date else f"{date}T12:00:00Z"
        env = {**os.environ, **({"GIT_COMMITTER_DATE": at, "GIT_AUTHOR_DATE": at}
                                if date else {})}
        return subprocess.run(["git", "-C", str(repo or self.work), *args], check=True, env=env,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, date: str, *, upward=None, lines=None, text: str | None = None,
               push: bool = True) -> str:
        f = self.work / BASE
        f.parent.mkdir(exist_ok=True)
        if text is None:
            data = json.loads(f.read_text()) if f.exists() else {"steps": {"3 (#7)": {}}}
            if upward is not None:
                data["upward"] = upward
            if lines is not None:
                data["steps"]["3 (#7)"]["now"] = lines
            text = json.dumps(data)
        f.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "change", date=date)
        if push:
            self.git("push", "-q", "origin", "main")
        return self.git("rev-parse", "HEAD")

    def merge_pr(self, number: int, date: str, *, bundle: str = "", **change) -> str:
        """A pull request merged with a merge commit, as GitHub reports it."""
        self.git("checkout", "-q", "-b", f"pr-{number}")
        self.commit(date, push=False, **change)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", f"Merge {number}", f"pr-{number}", date=date)
        self.git("push", "-q", "origin", "main")
        sha = self.git("rev-parse", "HEAD")
        self.answer(sha, [self.pr(number, sha)])
        if bundle:
            (self.freeze(bundle, date) / "publish.json").write_text(json.dumps(
                {"pr_url": f"https://github.com/org/repo/pull/{number}"}), encoding="utf-8")
        return sha

    def pr(self, number: int, sha: str, *, base: str = "main", merged: bool = True) -> dict:
        return {"html_url": f"https://github.com/org/repo/pull/{number}",
                "merged_at": "2026-07-05T12:00:00Z" if merged else None,
                "merge_commit_sha": sha, "base": {"ref": base}}

    def answer(self, sha: str, prs: list[dict]) -> None:
        (self.gh / sha).write_text(json.dumps(prs), encoding="utf-8")

    # -- the instance
    def freeze(self, iid: str, date: str) -> Path:
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** s\n", encoding="utf-8")
        (d / "patch.diff").write_text("diff --git a/x b/x\n", encoding="utf-8")
        (d / "check-gates.json").write_text("{}", encoding="utf-8")
        shutil.copyfile(TEMPLATES / "SUMMARY.md.tpl", d / "SUMMARY.md")
        signoff.record(d / "SUMMARY.md", action="accept", by="T", date=date)
        return d

    def act(self, *args: str) -> str:
        out, self.err = io.StringIO(), io.StringIO()
        with mock.patch.object(Config, "load", return_value=self.cfg), \
                redirect_stdout(out), redirect_stderr(self.err):
            self.rc = cli.main(["act", *args])
        return out.getvalue()

    def review(self, date: str, *args: str) -> str:
        self.act("log", "--date", date, "--append", *args)
        self.assertEqual(self.rc, 0, self.err.getvalue())
        return (self.cfg.process_dir / "act-log.md").read_text(encoding="utf-8")

    def recorded(self) -> list[dict]:
        return json.loads((self.cfg.process_dir / act_measures.RECORD).read_text())["windows"]

    # ------------------------------------------------------------------ Done when
    def test_a_review_records_each_measure_at_the_start_and_end_of_its_window(self):
        self.merge_pr(5, "2026-07-05", bundle="5", upward=["a -> b", "c -> d"])
        text = self.review("2026-07-10")
        (w,) = self.recorded()
        self.assertEqual((w["date"], w["target"]), ("2026-07-10", "org/repo@main"))
        self.assertEqual(w["start"]["commit"], self.first)      # before the first sign-off
        self.assertEqual(w["end"]["commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual([(m["name"], m["start"], m["end"], m["verdict"])
                          for m in w["measures"]],
                         [("upward imports", 1, 2, "worse"),
                          ("lines of big.py", 100, 100, "unchanged")])
        self.assertIn("## Architecture measures", text)
        self.assertIn("lines of big.py: 100 → 100, unchanged", text)

    def test_a_worse_measure_is_a_finding_with_the_bundles_that_moved_it(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.merge_pr(6, "2026-07-06", bundle="6", lines=120)    # better: not named
        self.merge_pr(7, "2026-07-07", bundle="7", upward=["a -> b"])   # file untouched
        sha = self.merge_pr(8, "2026-07-08", lines=125)          # by no bundle
        exposed = self.review("2026-07-10").split("## Process deltas")[0].split("\n\n")[1:]
        finding = next(ln for ln in "\n".join(exposed).splitlines()
                       if ln.startswith("- [architecture] "))
        self.assertIn("lines of big.py: 100 → 125, ⚠ got worse (higher is worse); moved by "
                      "issue_5 (+30; https://github.com/org/repo/pull/5, commit ", finding)
        self.assertIn("; no bundle of this instance (+5; https://github.com/org/repo/pull/8, "
                      f"commit {sha[:12]})", finding)
        self.assertNotIn("issue_6", finding)
        self.assertNotIn("issue_7", finding)
        self.assertNotIn("not fully attributed", finding)
        self.assertNotIn("upward imports", finding)

    def test_without_measures_nothing_changes(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.cfg.act_measures = []
        entries = act.index(self.cfg)
        pats = act.patterns(entries)
        with mock.patch.object(act_measures.subprocess, "run",
                               side_effect=AssertionError("a command ran")):
            index, preview = self.act("index"), self.act("log", "--date", "2026-07-10")
            log = self.review("2026-07-10")
            self.assertNotIn("rchitecture", leaves._act_prompt(self.cfg, "2026-07-11"))
        self.assertEqual(index, act.render_index(entries, pats, [], []) + "\n")
        self.assertEqual(preview, act.scaffold_entry(entries, pats, "2026-07-10") + "\n")
        self.assertEqual(log, f"# Act log\n\n\n{preview}")
        self.assertNotIn("rchitecture", index + preview)
        self.assertFalse((self.cfg.process_dir / act_measures.RECORD).exists())

    # ------------------------------------------------------------------ the window
    def test_the_next_window_starts_where_the_last_review_ended(self):
        end = self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.review("2026-07-05")                                # the same day as the merge
        self.merge_pr(6, "2026-07-05", bundle="6", lines=131)    # later that day
        self.review("2026-07-10")
        w = self.recorded()[1]
        self.assertEqual(w["start"], {"commit": end, "how": "where the last review ended"})
        self.assertEqual([v["bundles"] for v in w["measures"][1]["moved_by"]], [["issue_6"]])

    def test_the_automatic_review_measures_from_the_last_one_too(self):
        end = self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        with redirect_stderr(io.StringIO()):
            leaves.run_act(self.cfg, "2026-07-06")
            self.merge_pr(6, "2026-07-07", bundle="6", lines=131)
            leaves.run_act(self.cfg, "2026-07-08")               # covers issue_5 and issue_6
        first, second = self.recorded()
        self.assertEqual((first["start"]["commit"], second["start"]["commit"]), (self.first, end))
        log = (self.cfg.process_dir / "act-log.md").read_text(encoding="utf-8")
        self.assertIn("lines of big.py: 130 → 131, ⚠ got worse", log)
        prompt = leaves._act_prompt(self.cfg, "2026-07-08", None, [second])
        self.assertIn("lines of big.py: 130 → 131, ⚠ got worse", prompt)

    def test_the_first_window_after_an_older_review_starts_on_that_reviews_day(self):
        self.freeze("1", "2026-07-02")
        act.mark_reviewed(self.cfg, date="2026-07-06")           # reviewed before the measures
        before = self.merge_pr(5, "2026-07-05", lines=130)
        self.merge_pr(6, "2026-07-06", bundle="6", lines=140)    # that day: counted, not skipped
        self.review("2026-07-10")
        self.assertEqual(self.recorded()[0]["start"]["commit"], before)

    def test_a_since_review_starts_on_its_date_and_moves_no_later_window(self):
        first_end = self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.review("2026-07-06")
        mid = self.merge_pr(6, "2026-07-08", bundle="6", lines=140)
        self.merge_pr(7, "2026-07-12", bundle="7", lines=150)
        self.review("2026-07-13", "--since", "2026-07-10")
        self.assertEqual(self.recorded()[1]["start"]["commit"], mid)
        self.freeze("8", "2026-07-14")
        self.review("2026-07-15")                                # issue_6 is still to be judged
        self.assertEqual(self.recorded()[2]["start"]["commit"], first_end)

    def test_since_reviews_before_any_other_do_not_move_the_first_window(self):
        for reviewed in ("2026-07-03", ""):
            with self.subTest(reviewed=reviewed):
                shutil.rmtree(self.cfg.root, ignore_errors=True)
                if reviewed:
                    self.freeze("1", "2026-07-02")
                    act.mark_reviewed(self.cfg, date=reviewed)
                self.freeze("5", "2026-07-05")
                self.freeze("6", "2026-07-12")
                self.review("2026-07-13", "--since", "2026-07-10")
                self.freeze("7", "2026-07-16")
                self.review("2026-07-17", "--since", "2026-07-15")
                self.review("2026-07-20")                        # issue_5 is still unreviewed
                self.assertEqual(self.recorded()[2]["start"]["how"],
                                 "the branch before 2026-07-03, the date of the last review"
                                 if reviewed else
                                 "the branch before 2026-07-05, the first sign-off")

    def test_a_review_that_could_not_read_the_branch_does_not_move_the_first_window(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.freeze("6", "2026-07-12")
        for reviewed in ("2026-07-03", ""):
            with self.subTest(reviewed=reviewed):
                shutil.rmtree(self.cfg.process_dir, ignore_errors=True)
                if reviewed:
                    act.mark_reviewed(self.cfg, [], date=reviewed)
                self.cfg.repo_checkouts = {"org/repo": str(self.tmp / "nowhere")}
                self.review("2026-07-10")
                self.assertIn("no checkout of org/repo", self.recorded()[0]["end"]["how"])
                self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
                self.freeze(f"7{reviewed}", "2026-07-14")        # all else is reviewed by now
                self.assertIn("lines of big.py: 100 → 130, ⚠ got worse",
                              self.review("2026-07-15"))

    def test_a_commit_at_midnight_belongs_to_the_day_it_opens(self):
        for when, sha in (("2026-07-04T23:59:59Z", "eve"), ("2026-07-05T00:00:00Z", "day")):
            self.git("commit", "-q", "--allow-empty", "-m", sha, date=when)
        self.git("push", "-q", "origin", "main")
        self.freeze("5", "2026-07-05")
        self.review("2026-07-10", "--since", "2026-07-05")
        self.assertEqual(self.recorded()[0]["start"]["commit"],
                         self.git("rev-parse", "HEAD^"))

    def test_a_since_text_that_is_no_date_is_not_measured(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.assertIn("from not measured (no date to start from)",
                      self.act("log", "--date", "2026-07-10", "--since", "2026-07"))

    def test_rewritten_history_is_not_measured(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.review("2026-07-06")
        self.git("reset", "-q", "--hard", self.first)
        self.git("push", "-q", "-f", "origin", "main")
        self.merge_pr(6, "2026-07-08", bundle="6", lines=90)
        self.review("2026-07-10")
        w = self.recorded()[1]
        self.assertIsNone(w["start"]["commit"])
        self.assertIn("not in the branch's history", w["start"]["how"])
        self.assertEqual({m["verdict"] for m in w["measures"]}, {"not measured"})

    def test_a_preview_records_nothing(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.assertIn("got worse", self.act("index"))
        self.assertIn("got worse", self.act("log", "--date", "2026-07-10"))
        self.assertFalse((self.cfg.process_dir / act_measures.RECORD).exists())

    # ------------------------------------------------------------------ reading
    def test_the_checkout_is_not_touched(self):
        f = self.primary / BASE
        f.write_text("my own edit", encoding="utf-8")
        (self.primary / "untracked").write_text("x", encoding="utf-8")
        self.git("checkout", "-q", "-b", "mine", repo=self.primary)
        self.git("fetch", "-q", "origin", repo=self.primary)     # the human's own FETCH_HEAD
        self.git("branch", "-q", "backup", repo=self.primary)
        self.git("config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/backup",
                 repo=self.primary)                              # git applies this one as well
        hook = self.tmp / "hooked"
        fsmonitor = self.tmp / "fsmonitor"
        fsmonitor.write_text(f"#!/bin/sh\ntouch {hook}\n", encoding="utf-8")
        fsmonitor.chmod(0o755)
        self.git("config", "core.fsmonitor", str(fsmonitor), repo=self.primary)

        def seen() -> tuple:
            return (self.git("-c", "core.fsmonitor=", "status", "--porcelain", repo=self.primary),
                    self.git("for-each-ref", "refs/heads", repo=self.primary),
                    self.git("symbolic-ref", "HEAD", repo=self.primary),
                    self.git("worktree", "list", repo=self.primary), f.read_text(),
                    (self.primary / ".git" / "FETCH_HEAD").read_text())

        before = seen()
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.assertIn("100 → 130", self.act("index"))
        self.assertEqual(seen(), before)
        self.assertFalse(hook.exists())

    def test_what_cannot_be_read_is_not_measured_and_never_unchanged(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.cfg.act_measures = [
            {**EDGES, "name": "no file", "file": "checks/gone.json"},
            {**EDGES, "name": "no key", "key": ["steps", "9", "now"]},
            {**EDGES, "name": "no position", "key": ["upward", 4]},
            {**EDGES, "name": "text", "key": ["upward", 0]},
            {**EDGES, "name": "no direction", "worse": "up"},
            {**EDGES, "name": "a date as key", "key": datetime.date(2026, 7, 1)},
            {**EDGES, "name": "no target", "target": "org/repo"},
            {**EDGES, "name": "outside", "file": "../secret.json"},
            {**EDGES, "name": "no checkout", "target": "org/other@main"},
            {**EDGES, "name": "no branch", "target": "org/repo@gone"},
            "not a table"]
        text = self.review("2026-07-10")
        rows = [m for w in self.recorded() for m in w["measures"]]
        self.assertEqual(len(rows), 11)
        for m in rows:
            with self.subTest(m["name"]):
                self.assertEqual((m["start"], m["end"], m["verdict"]),
                                 (None, None, "not measured"))
                self.assertTrue(m["start_why"] and m["end_why"])
        self.assertNotIn("[architecture]", text)
        self.assertNotIn(str(self.tmp), text + json.dumps(rows))   # the record is shared

    def test_a_measure_that_exists_only_at_the_end_is_not_compared(self):
        self.commit("2026-07-02", text="{}")
        self.merge_pr(5, "2026-07-05", bundle="5", text=json.dumps({"upward": ["a", "b"]}))
        text = self.review("2026-07-10", "--since", "2026-07-03")
        self.assertIn(f"upward imports: not measured ({BASE} has no upward) → 2; not compared",
                      text)
        self.assertNotIn("[architecture]", text)

    def test_values_and_directions(self):
        m = act_measures.parse({**EDGES, "key": []})
        for text, want in (("41", 41), ("2.5", 2.5), ("[1, 2, 3]", 3), ("{}", 0),
                           ("true", None), ("NaN", None), ("1e999", None), ("9" * 400, None), ('"7"', None),
                           ("null", None), ("nope", None), ("[" * 200_000, None)):
            with self.subTest(text[:9]):
                self.assertEqual(act_measures.value_at(
                    self.work, self.commit("2026-07-02", text=text), m)[0], want)
        self.commit("2026-07-03", text="80")
        self.merge_pr(5, "2026-07-05", bundle="5", text="70.5")
        self.cfg.act_measures = [{**EDGES, "name": "coverage", "key": [], "worse": "lower"},
                                 {**EDGES, "name": "debt", "key": []}]
        text = self.act("log", "--date", "2026-07-10", "--since", "2026-07-04")
        self.assertIn("coverage: 80 → 70.5, ⚠ got worse (lower is worse); moved by issue_5 (-9.5",
                      text)
        self.assertIn("debt: 80 → 70.5, better", text)

    def test_a_failed_fetch_measures_to_the_last_fetched_commit_and_says_so(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.git("fetch", "-q", "origin", repo=self.primary)
        end = self.git("rev-parse", "HEAD")
        self.merge_pr(6, "2026-07-06", bundle="6", lines=140)
        (self.tmp / "origin.git").rename(self.tmp / "away.git")
        text = self.review("2026-07-10")
        self.assertIn("origin/main as last fetched: the fetch failed", text)
        self.assertEqual(self.recorded()[0]["end"]["commit"], end)
        (self.tmp / "away.git").rename(self.tmp / "origin.git")
        self.freeze("9", "2026-07-11")
        self.assertIn("130 → 140, ⚠ got worse", self.review("2026-07-12"))

    # ------------------------------------------------------------------ attribution
    def test_no_bundle_is_named_without_evidence(self):
        sha = self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        for prs, why in (
                (None, "GitHub could not be asked"),
                ([], "GitHub names no merged pull request"),
                ([self.pr(5, "x", merged=False)], "GitHub names no merged pull request"),
                ([self.pr(5, "x", base="other")], "GitHub names no merged pull request"),
                ([self.pr(5, "x"), self.pr(6, "y")], "GitHub names more than one"),
                (["?"], "GitHub names no merged pull request")):
            with self.subTest(why, prs=prs):
                (self.gh / sha).unlink(missing_ok=True)
                if prs is not None:
                    self.answer(sha, prs)
                text = self.act("log", "--date", "2026-07-10")
                self.assertIn(f"moved by commit {sha[:12]} (+30; no bundle named: {why}", text)
                self.assertNotIn("issue_5", text.split("moved by", 1)[1])

    def test_a_commit_where_the_value_cannot_be_read_is_told(self):
        self.merge_pr(5, "2026-07-05", bundle="5", text="broken")
        self.merge_pr(6, "2026-07-06", bundle="6",
                      text=json.dumps({"upward": ["a", "b"], "steps": {}}))
        text = self.review("2026-07-10")
        self.assertIn("upward imports: 1 → 2, ⚠ got worse (higher is worse); not fully "
                      f"attributed: 2 commit(s) changed {BASE} where the value cannot be read",
                      text)

    # ------------------------------------------------------------------ the record
    def test_a_record_that_cannot_be_read_is_left_alone(self):
        self.merge_pr(5, "2026-07-05", bundle="5", lines=130)
        self.cfg.process_dir.mkdir(parents=True)
        path = self.cfg.process_dir / act_measures.RECORD
        for broken in ("<<<<<<< ours", "[]", '{"windows": [1]}'):
            with self.subTest(broken):
                path.write_text(broken, encoding="utf-8")
                self.review("2026-07-10", "--all")
                self.assertEqual(path.read_text(encoding="utf-8"), broken)
                self.assertIn("architecture measures not recorded", self.err.getvalue())

    def test_the_rows_come_from_pdca_toml(self):
        toml = next(TEMPLATES.parent / n for n in ("pdca.toml.jinja", "pdca.toml")
                    if (TEMPLATES.parent / n).exists()).read_text(encoding="utf-8")
        row = toml[toml.index("# [[act.measures]]"):].split("\n\n")[0]
        root = self.tmp / "loaded"
        root.mkdir()
        (root / "pdca.toml").write_text('[project]\nname = "x"\n' + "\n".join(
            ln.removeprefix("# ") for ln in row.splitlines()), encoding="utf-8")
        (raw,) = Config.load(root).act_measures
        self.assertEqual(act_measures.parse(raw).problem, "")
        (root / "pdca.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
        self.assertEqual(Config.load(root).act_measures, [])


if __name__ == "__main__":
    unittest.main()
