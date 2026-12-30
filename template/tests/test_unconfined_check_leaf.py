"""A Check leaf the harness cannot confine is refused, or §6 says it ran unconfined (#982).

A reviewer or advisory re-runs the bundle's untrusted tests. A claude or codex one runs under the
harness's policy or not at all (#936, #981). Any other (gemini, ``generic``, a family of the
instance's own) used to run with everything the operator can read, and nothing in the bundle said
so. Now, for the reviewer AND an advisory:

* ``Refused`` (a): with no ``[leaves.sandbox] posture_reason`` the leaf is not spawned, and that is
  filed as a refused claude leaf is;
* ``Accepted`` (b): with one it runs as before, and §6 holds one open row about it;
* ``Started``: that row says "ran" of a leaf whose process started, never of one that was only
  about to be started. Here Check spawns real commands;
* ``SharedId``: so does each of the advisory leaves that share an id;
* ``Record`` (c): the row is told from a record written before the spawn, so nothing configured
  or refused later changes it, and a leaf no record can be written for is not spawned;
* ``Afresh`` (c): a new Check shows none of an earlier one's rows;
* ``Confined`` (d): a leaf the harness confines runs as before and gets no row;
* ``DoctorRow`` (e): ``pdca doctor`` says beforehand what Check will do.

Each bundle starts at BUILT and ``driver.run_issue`` runs the real Check, gates first. Outside
``Started`` only the vendor's CLI is faked, at ``progress.run_with_heartbeat``, which gets the
final argv: the judging, the record, the retry loop, the harvest and the §6 row are production
code. Nothing this change adds is imported, so with it reverted the file still loads, and what
fails then fails on an assertion.

    cd template && PYTHONPATH=src python3 -m unittest tests.test_unconfined_check_leaf
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import (assemble, autoiterate, do_safety, doctor, driver, flow, gates, leaves,
                          signoff, state, unfinished)
from pdca_harness.config import Config, LeafConfig

# A codex leaf is tried on the fake `codex` of its own suite, never on the host's (#981).
_SPEC = importlib.util.spec_from_file_location(
    "codex_check_leaf_cells", Path(__file__).with_name("test_codex_check_leaf_confine.py"))
_codex_cells = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_codex_cells)

SITES = ("review", "advisory")
#: One leaf per kind of family the harness has no confinement for, with its argv.
UNCONFINED = {"gemini": ["gemini", "-p"], "generic": ["review-cli", "--json"],
              "acme": ["acme-review"]}
CLAUDE = ["claude", "-p"]
CODEX = ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check"]
REASON = "the lens runs on a throwaway VM; see ADR-x"
LATER = "we now accept it for the network grant"
#: What a §6 row says of a leaf that started, of one that may have, and of an unreadable record.
RAN, MAY_HAVE = "ran unconfined", "may have run unconfined"
UNKNOWN = "confinement is not known"
#: The records, spelled here: their names in the bundle are part of the contract.
RECORDS = "check-unconfined-*.json"
REVIEWER_RECORD = "check-unconfined-review.json"


def _advisory_record(leaf_id: str) -> str:
    return f"check-unconfined-advisory-{leaf_id}.json"


class _Check(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="pdca-982-")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        home, codex_home, self.bin = (self.tmp / n for n in ("home", "codex-home", "bin"))
        for made in (home, codex_home, self.bin):
            made.mkdir()
        _codex_cells.fake_codex(self.bin)
        # A fake home, and nothing in the flow's environment that refuses a confined leaf.
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "HOME": str(home), "CODEX_HOME": str(codex_home)}, clear=True))
        self.enterContext(mock.patch("pwd.getpwuid", return_value=mock.Mock(
            pw_dir=str(home), pw_shell="/bin/sh")))
        self.cfg = Config(
            root=self.tmp, bundle_root=self.tmp / "results", process_dir=self.tmp / "process",
            templates_dir=self.tmp / "templates", default_branch="main",
            tracker_system="github", tracker_url="", issue_id_example="#1",
            builder=LeafConfig(mode="stub", family="claude"),
            reviewer=LeafConfig(mode="stub", family="codex"))
        self.err = io.StringIO()
        #: leaf id → what its CLI does, "ok" when unset; a list says it spawn by spawn
        self.does: dict[str, str | list[str]] = {}
        self.writes = "ok\n"
        self.spawned: list[tuple[str, list[str], list[str]]] = []   # (leaf, argv, records then)
        self.n = 0

    # ---- the setup -----------------------------------------------------------------------------
    def leaf(self, site: str, family: str, argv: list[str] | None = None) -> str:
        """Configure one Check leaf at ``site``, the other one a stub or none; return its id."""
        argv = list(argv or UNCONFINED[family])
        self.cfg.reviewer = LeafConfig(mode="stub", family="codex")
        self.cfg.advisory_leaves = []
        if site == "review":
            self.cfg.reviewer = LeafConfig(mode="command", family=family, argv=argv)
            return "reviewer"
        self.cfg.advisory_leaves = [self.spec("lens", family, argv)]
        return "lens"

    @staticmethod
    def spec(leaf_id: str, family: str, argv: list[str] | None = None) -> dict:
        named = {"id": leaf_id} if leaf_id else {}
        return {**named, "mode": "command", "family": family,
                "argv": list(argv or UNCONFINED[family])}

    def confined(self) -> None:
        """The same leaves, now ones the harness confines, and no reason left."""
        self.cfg.leaf_posture_reason = ""
        if self.cfg.reviewer.mode == "command":
            self.cfg.reviewer = LeafConfig(mode="command", family="claude", argv=list(CLAUDE))
        self.cfg.advisory_leaves = [self.spec(s.get("id"), "claude", CLAUDE)
                                    for s in self.cfg.advisory_leaves]

    def built(self, *, hint: str = "likely-fix", notes: str = "# notes\n") -> Path:
        self.n += 1
        d = self.cfg.bundle(f"982{self.n}")
        d.mkdir(parents=True)
        return self.rebuilt(d, hint=hint, notes=notes)

    def rebuilt(self, d: Path, *, hint: str = "likely-fix", notes: str = "# notes\n") -> Path:
        (d / "brief.md").write_text(
            f"- **Slug:** x\n- **Defect:** x\n- **Disposition hint:** {hint}\n", encoding="utf-8")
        (d / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
        (d / "build-notes.md").write_text(notes, encoding="utf-8")
        self.assertEqual(state.state(d), state.BUILT)
        return d

    def cli(self, argv, *, cwd, label, on_spawn=None, **_kw):
        """The vendor's CLI, as its spawn runs it. It notes what the bundle held just before."""
        what, name = label.rsplit(" ", 1)
        leaf = "reviewer" if what == "Check review" else what.removeprefix("Advisory ")
        bundle = self.cfg.bundle_root / name
        self.spawned.append((leaf, list(argv), self.records(bundle)))
        how = self.does.get(leaf, "ok")
        how = how.pop(0) if isinstance(how, list) else how
        if how == "killed at the spawn":   # the driver goes before it could know of a process
            raise KeyboardInterrupt
        if on_spawn is not None and how != "is not reported":
            on_spawn()                     # the process is there, as the real runner says
        if how == "killed":
            raise KeyboardInterrupt
        if how == "fails":
            return 1, "boom\n", True
        if how == "erases":
            for record in bundle.glob(RECORDS):
                record.unlink()
        if how != "files nothing":
            artifact = "check-review.md" if leaf == "reviewer" else f"check-advisory-{leaf}.md"
            (Path(cwd) / artifact).write_text(self.writes, encoding="utf-8")
        return 0, "", True

    def drive(self, d: Path, call=None, *, real: bool = False):
        """Run the bundle to its next halt, or ``call``; the vendor's CLI is faked unless
        ``real``."""
        faked = contextlib.nullcontext() if real else mock.patch.object(
            leaves.progress, "run_with_heartbeat", self.cli)
        with faked, redirect_stderr(self.err), redirect_stdout(io.StringIO()):
            return call() if call else driver.run_issue(d, self.cfg)

    def checked(self, d: Path | None = None, *, real: bool = False) -> Path:
        d = d or self.built()
        self.spawned.clear()
        self.assertEqual(self.drive(d, real=real), state.AWAITING_SIGNOFF, self.err.getvalue())
        return d

    def killed(self, leaf: str, how: str | list[str] = "killed", d: Path | None = None) -> Path:
        """Bundle ``d``, or a fresh one, whose Check dies at ``leaf``: it is left at CHECKED."""
        d = d or self.built()
        self.does[leaf] = how
        with self.assertRaises(KeyboardInterrupt):
            self.drive(d)
        self.does.clear()
        self.assertEqual(state.state(d), state.CHECKED)
        return d

    # ---- what the bundle says ------------------------------------------------------------------
    @staticmethod
    def open(d: Path) -> list[str]:
        return signoff.open_needs_human(d / "SUMMARY.md")

    def rows(self, d: Path) -> list[str]:
        """Every open §6 row about a leaf's confinement."""
        return [row for row in self.open(d) if any(t in row for t in (RAN, MAY_HAVE, UNKNOWN))]

    def one(self, d: Path, *says: str) -> str:
        rows = self.rows(d)
        self.assertEqual(len(rows), 1, self.open(d))
        for text in says:
            self.assertIn(text, rows[0])
        return rows[0]

    def ids(self) -> list[str]:
        return [leaf for leaf, _argv, _held in self.spawned]

    def not_run(self, d: Path, leaf: str) -> str:
        """The bundle says ``leaf`` did not run, as it does for #936's; return its error log."""
        review = leaf == "reviewer"
        log = d / (state.REVIEW_ERROR_LOG if review else f"check-advisory-{leaf}.error.log")
        artifact = d / ("check-review.md" if review else f"check-advisory-{leaf}.md")
        self.assertTrue(state.leaf_ran_and_failed(log), "no settled error log")
        self.assertEqual(assemble.leaf_status(artifact.read_text(encoding="utf-8")),
                         assemble.LEAF_STATUS_STARTUP)
        self.assertTrue(any("leaf did not run" in row for row in self.open(d)), self.open(d))
        return log.read_text(encoding="utf-8")

    def refused(self, d: Path, leaf: str, *says: str) -> None:
        """The harness did not spawn ``leaf``, and its error log ``says`` why."""
        self.assertNotIn(leaf, self.ids(), "spawned")
        log = self.not_run(d, leaf)
        for what in ("did NOT spawn the leaf", *says):
            self.assertIn(what, log)

    @staticmethod
    def records(d: Path) -> list[str]:
        return sorted(p.name for p in d.glob(RECORDS))


class Refused(_Check):
    def test_with_no_reason_the_leaf_is_not_spawned(self) -> None:
        for family in UNCONFINED:
            for site in SITES:
                with self.subTest(family=family, site=site):
                    leaf = self.leaf(site, family)
                    d = self.checked()
                    self.refused(d, leaf, f'family "{family}"', "claude or codex leaf",
                                 "[leaves.sandbox] posture_reason")
                    self.assertEqual((self.rows(d), self.records(d)), ([], []))

    def test_the_refusal_quotes_nothing_of_the_command(self) -> None:
        # An operator may keep a token in it, and the bundle may be published.
        for site in SITES:
            with self.subTest(site=site):
                leaf = self.leaf(site, "generic", ["env", "TOKEN=s3cret", "review-cli"])
                d = self.checked()
                self.refused(d, leaf, 'family "generic"')
                for p in d.iterdir():
                    if p.is_file():
                        self.assertNotIn("s3cret", p.read_text(encoding="utf-8"), p.name)
                self.assertNotIn("s3cret", self.err.getvalue())

    def test_a_reason_that_is_no_text_is_none(self) -> None:
        for reason in ("", "  \n", 5, True, None):
            with self.subTest(reason=reason):
                self.cfg.leaf_posture_reason = reason
                leaf = self.leaf("review", "gemini")
                self.refused(self.checked(), leaf, "posture_reason")

    def test_a_reason_accepts_no_leaf_the_harness_refuses_to_confine(self) -> None:
        # The harness has a policy for these two; it cannot put it on this argv, or in this flow.
        self.cfg.leaf_posture_reason = REASON
        for family, argv, env, says in (
                ("claude", ["npx", "claude", "-p"], {}, '"npx"'),
                ("", ["my-reviewer"], {}, '"my-reviewer"'),
                ("claude", CLAUDE, {"NODE_OPTIONS": "--require=/x"}, "`NODE_OPTIONS`"),
                ("generic", CLAUDE, {"NODE_OPTIONS": "--require=/x"}, "`NODE_OPTIONS`"),
                ("codex", ["codex", "exec", "--yolo"], {}, "--yolo")):
            for site in SITES:
                with self.subTest(argv=argv, env=env, site=site), mock.patch.dict(os.environ, env):
                    leaf = self.leaf(site, family, argv)
                    d = self.checked()
                    self.refused(d, leaf, says)
                    self.assertEqual((self.rows(d), self.records(d)), ([], []))

    def test_vendor_complement_makes_no_second_pick(self) -> None:
        self.cfg.advisory_selection = {"mode": "vendor-complement"}
        self.cfg.advisory_leaves = [self.spec("other", "gemini"),
                                    self.spec("own", "claude", CLAUDE)]
        d = self.built()
        leaves._record_loop_attempt(d, 1, LeafConfig(mode="command", family="codex", argv=["x"]),
                                    self.cfg)
        self.checked(d)
        self.refused(d, "other", 'family "gemini"')
        self.assertEqual(self.spawned, [])

    def test_a_leaf_that_is_a_stub_or_is_never_reached_is_neither(self) -> None:
        self.cfg.dependency_halt = True
        self.cfg.doctor_checks = [{"id": "protoc", "cmd": "false", "hint": "install it"}]
        for why, built in (("close", {"hint": "duplicate"}), ("halt", {
                "notes": "NEEDS-HUMAN external dependency: protoc — not here\n"}), ("stub", {})):
            for reason in ("", REASON):
                with self.subTest(why=why, reason=reason):
                    self.cfg.leaf_posture_reason = reason
                    self.leaf("review", "gemini")
                    if why == "stub":
                        self.cfg.reviewer.mode = "stub"
                    d = self.checked(self.built(**built))
                    self.assertEqual((self.spawned, self.rows(d), self.records(d)), ([], [], []))
                    self.assertFalse((d / state.REVIEW_ERROR_LOG).exists())


class Accepted(_Check):
    def setUp(self) -> None:
        super().setUp()
        self.cfg.leaf_posture_reason = REASON

    def test_the_leaf_runs_as_before_and_section_6_says_so(self) -> None:
        for family, argv in UNCONFINED.items():
            for site in SITES:
                with self.subTest(family=family, site=site):
                    leaf = self.leaf(site, family)
                    d = self.checked()
                    self.assertEqual([(i, a) for i, a, _ in self.spawned], [(leaf, argv)])
                    self.one(d, RAN, f'(family "{family}")', json.dumps(REASON),
                             "Check's reviewer" if site == "review" else 'Check\'s advisory "lens"')
                    self.assertFalse(any("leaf did not run" in row for row in self.open(d)))

    def test_a_scoped_family_keeps_its_flag_and_its_grant(self) -> None:
        self.cfg.families = {"acme": {"settings_scope_argv": ["--setting-sources", "project"]}}
        self.cfg.leaf_unsandboxed_commands = ["docker *"]
        for site in SITES:
            with self.subTest(site=site):
                self.leaf(site, "acme")
                self.one(self.checked(), RAN)
                self.assertEqual(self.spawned[0][1],
                                 ["acme-review", "--setting-sources", "project"])

    def test_a_gemini_leaf_that_names_claude_code_is_one_like_any_other(self) -> None:
        for reason in (REASON, ""):
            with self.subTest(reason=reason):
                self.cfg.leaf_posture_reason = reason
                self.err = io.StringIO()
                leaf = self.leaf("review", "gemini", CLAUDE)
                d = self.checked()
                self.assertEqual(self.err.getvalue().count('set `family = "claude"`'), 1)
                if reason:
                    self.one(d, RAN, '"gemini"')
                else:
                    self.refused(d, leaf, 'family "gemini"')

    def test_each_leaf_has_its_own_row_one_at_a_time_or_together(self) -> None:
        # Ids an operator may choose: a driver's note's, the reviewer's, and names a file would
        # end on or that a pattern would read.
        ids = ["reviewer", "review", "decorrelation", "lens.error.log", "a.json", "[x]*", "é b"]
        for width in (1, 0):
            with self.subTest(width=width):
                self.cfg.check_leaf_concurrency = width
                self.leaf("review", "gemini")
                self.cfg.advisory_leaves = [self.spec(i, "generic") for i in ids]
                d = self.checked()
                self.assertEqual(len(self.spawned), 1 + len(ids))
                rows = self.rows(d)
                self.assertEqual(len(rows), 1 + len(ids), rows)
                self.assertEqual(sum("Check's reviewer (" in row for row in rows), 1, rows)
                for i in ids:
                    named = f"advisory {json.dumps(i, ensure_ascii=False)} ("
                    self.assertEqual(sum(named in row for row in rows), 1, (i, rows))

    def test_a_leaf_that_failed_or_filed_nothing_ran_all_the_same(self) -> None:
        for how in ("fails", "files nothing"):
            for site in SITES:
                with self.subTest(how=how, site=site):
                    leaf = self.leaf(site, "gemini")
                    self.does = {leaf: how}
                    self.one(self.checked(), RAN)
                    self.assertEqual(self.ids(), [leaf])

    def test_the_row_asks_for_no_rebuild_stops_none_and_is_not_deferred(self) -> None:
        self.cfg.auto_iterate = True
        self.leaf("advisory", "gemini")
        d = self.checked()
        items = [i for i in assemble.collect_needs_human(d, self.cfg) if RAN in i.text]
        self.assertEqual([(i.kind, i.no_verdict) for i in items], [(assemble.HUMAN, True)])
        self.assertFalse(autoiterate.eligible(assemble.collect_needs_human(d, self.cfg)))
        self.writes = "- NEEDS-HUMAN [impl] — off-by-one at src/x.py:12\n"
        d = self.checked()
        self.one(d, RAN)
        fired = self.drive(d, lambda: flow._maybe_auto_iterate(
            self.cfg, d, by="t", today="2026-01-01", apply_now=False))
        self.assertTrue(fired)
        ledger = d / autoiterate.DEFERRED_FILE
        self.assertNotIn(RAN, ledger.read_text(encoding="utf-8") if ledger.exists() else "")


class Started(_Check):
    """A leaf Check was only about to start is not one that ran. Each command here is really
    spawned, headless and, the reviewer's, in the terminal, with and without the wrapper a memory
    bound puts before it. That is `env --` here, which any host has: like `systemd-run … --`, it
    starts whether the leaf's own command can or not."""

    #: (site, interactive, the bound's wrapper)
    WAYS = [(site, interactive, wrapper) for site, interactive in (
        ("review", False), ("review", True), ("advisory", False))
        for wrapper in ([], ["env", "--"])]

    def setUp(self) -> None:
        super().setUp()
        self.cfg.leaf_posture_reason = REASON

    def script(self, name: str, *lines: str, shebang: str = "#!/bin/sh", mode: int = 0o755) -> str:
        path = self.bin / name
        path.write_text("\n".join([shebang, *lines, ""]), encoding="utf-8")
        path.chmod(mode)
        return name

    def ran_for_real(self, way: tuple, argv: list[str], d: Path | None = None) -> Path:
        site, interactive, wrapper = way
        self.leaf(site, "gemini", argv)
        self.cfg.reviewer.interactive = interactive
        with mock.patch.object(leaves, "_memory_cap_prefix", return_value=list(wrapper)):
            return self.checked(d, real=True)

    def test_a_command_that_cannot_be_started_did_not_run_and_that_is_all(self) -> None:
        for what, command in (
                ("not installed", "no-such-cli"),
                ("not there", str(self.tmp / "no-such-cli")),
                ("not executable", str(self.bin / self.script("plain", mode=0o644))),
                ("no interpreter", self.script("astray", shebang="#!/no/such/interpreter")),
                ("env finds none", self.script("lost", shebang="#!/usr/bin/env no-such-cli"))):
            for way in self.WAYS:
                with self.subTest(what, way=way):
                    d = self.ran_for_real(way, [command, "-p"])
                    self.not_run(d, "reviewer" if way[0] == "review" else "lens")
                    self.assertEqual((self.rows(d), self.records(d)), ([], []))

    def test_one_that_started_ran_on_the_argv_it_always_had(self) -> None:
        said = self.tmp / "said"
        for how in ("exit 0", "exit 3"):   # it filed its review, or it failed
            self.script("cli", f"printf '%s\\n' \"$@\" > '{said}'",
                        "for f in check-review.md check-advisory-lens.md; do echo ok > $f; done",
                        how)
            for way in self.WAYS:
                with self.subTest(how, way=way):
                    said.unlink(missing_ok=True)
                    d = self.ran_for_real(way, ["cli", "-p"])
                    self.one(d, RAN, '(family "gemini")', json.dumps(REASON))
                    self.assertFalse(any("leaf did not run" in row for row in self.open(d)))
                    words = said.read_text(encoding="utf-8").splitlines()
                    self.assertEqual(words[:1] if way[1] else words, ["-p"])   # a seed follows it

    def test_a_driver_gone_at_the_spawn_can_only_say_that_it_may_have_run(self) -> None:
        for site in SITES:
            for resumed in ("refused", "run again"):
                with self.subTest(site=site, resumed=resumed):
                    self.cfg.leaf_posture_reason = REASON
                    leaf = self.leaf(site, "gemini")
                    d = self.killed(leaf, "killed at the spawn")
                    self.cfg.leaf_posture_reason = LATER if resumed == "run again" else ""
                    self.checked(d)
                    if resumed == "refused":
                        self.refused(d, leaf, "posture_reason")
                        self.one(d, MAY_HAVE, '(family "gemini")', json.dumps(REASON))
                    else:
                        self.one(d, RAN, json.dumps(LATER))

    def test_nor_can_it_take_back_a_start_that_an_earlier_one_saw(self) -> None:
        for site in SITES:
            with self.subTest(site=site):
                self.cfg.leaf_posture_reason = REASON
                leaf = self.leaf(site, "gemini")
                d = self.killed(leaf)
                self.cfg.leaf_posture_reason = LATER
                self.killed(leaf, "killed at the spawn", d)
                self.cfg.leaf_posture_reason = ""
                self.checked(d)
                rows = self.rows(d)
                self.assertEqual(len(rows), 2, rows)
                for row, *says in ((rows[0], RAN, json.dumps(REASON)),
                                   (rows[1], MAY_HAVE, json.dumps(LATER))):
                    for text in says:
                        self.assertIn(text, row)

    def test_a_leaf_that_exited_0_ran_even_if_nothing_reported_its_start(self) -> None:
        for site in SITES:
            with self.subTest(site=site):
                self.does = {self.leaf(site, "gemini"): "is not reported"}
                self.one(self.checked(), RAN)

    def test_a_bounds_wrapper_that_died_first_says_no_more_either(self) -> None:
        # `systemd-run` that cannot reach the user bus, say. All Check has is that exit.
        self.script("cli", f"echo ran > '{self.tmp / 'ran'}'")
        for way in (("review", False, ["sh", "-c", "exit 42", "wrapper"]),
                    ("advisory", False, ["sh", "-c", "exit 42", "wrapper"])):
            with self.subTest(way=way):
                self.one(self.ran_for_real(way, ["cli"]), MAY_HAVE)
                self.assertFalse((self.tmp / "ran").exists())

    def test_a_leaf_that_ran_keeps_its_row_when_the_resume_cannot_start_it(self) -> None:
        for way in self.WAYS:
            with self.subTest(way=way):
                self.cfg.leaf_posture_reason = REASON
                leaf = self.leaf(way[0], "gemini")
                d = self.killed(leaf)
                self.cfg.leaf_posture_reason = LATER
                self.ran_for_real(way, ["no-such-cli"], d)
                self.not_run(d, leaf)
                self.one(d, RAN, json.dumps(REASON))


class SharedId(_Check):
    """Two ``[[leaves.advisory]]`` tables may share an id, or have none and so both be `advisory`.
    They run one after another into one artifact, and each is named in §6."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg.leaf_posture_reason = REASON

    def named(self, d: Path, *leaves_: str) -> None:
        """§6 has exactly one row for each of these, as "<id>" (family "<family>"…"""
        rows = self.rows(d)
        self.assertEqual(len(rows), len(leaves_), rows)
        for named in leaves_:
            self.assertEqual(sum(f"advisory {named}" in row for row in rows), 1, (named, rows))

    def test_each_of_them_that_ran_unconfined_has_a_row(self) -> None:
        for specs, named in (
                ([("lens", "gemini"), ("lens", "acme")],
                 ['"lens" (family "gemini")', '"lens" (family "acme")']),
                ([("", "gemini"), ("", "generic")],
                 ['"advisory" (family "gemini")', '"advisory" (family "generic")']),
                ([("", "gemini"), ("", "gemini")],
                 ['"advisory" (family "gemini")', '"advisory" (family "gemini", number 2']),
                ([("lens", "claude", CLAUDE), ("lens", "gemini"), ("other", "gemini")],
                 ['"lens" (family "gemini")', '"other" (family "gemini")'])):
            for width in (1, 0):
                with self.subTest(specs=specs, width=width):
                    self.cfg.check_leaf_concurrency = width
                    self.cfg.advisory_leaves = [self.spec(*spec) for spec in specs]
                    d = self.checked()
                    self.assertEqual(len(self.spawned), len(specs))
                    self.named(d, *named)

    def test_a_resume_forgets_none_of_them(self) -> None:
        pair = [("lens", "gemini"), ("lens", "acme")]
        self.cfg.advisory_leaves = [self.spec(*spec) for spec in pair]
        d = self.killed("lens", ["ok", "killed"])   # the first had filed its review by then
        self.confined()
        self.checked(d)
        self.assertEqual(self.spawned, [])
        self.named(d, '"lens" (family "gemini")', '"lens" (family "acme")')

    def test_a_family_changed_before_the_resume_leaves_both_named(self) -> None:
        self.leaf("advisory", "gemini")
        d = self.killed("lens")
        self.leaf("advisory", "acme")
        self.cfg.leaf_posture_reason = LATER
        self.checked(d)
        self.named(d, '"lens" (family "gemini")', '"lens" (family "acme")')

    def test_one_that_could_not_be_started_takes_no_other_ones_row(self) -> None:
        cli = self.bin / "cli"
        cli.write_text("#!/bin/sh\necho ok > check-advisory-lens.md\n", encoding="utf-8")
        cli.chmod(0o755)
        for order in (1, -1):
            with self.subTest(order=order):
                self.cfg.advisory_leaves = [self.spec("lens", "gemini", ["cli"]),
                                            self.spec("lens", "acme", ["no-such-cli"])][::order]
                self.named(self.checked(real=True), '"lens" (family "gemini")')


class Record(_Check):
    def setUp(self) -> None:
        super().setUp()
        self.cfg.leaf_posture_reason = REASON

    def test_it_is_there_before_the_leaf_starts(self) -> None:
        for site, name in (("review", REVIEWER_RECORD), ("advisory", _advisory_record("lens"))):
            with self.subTest(site=site):
                self.leaf(site, "gemini")
                d = self.checked()
                self.assertEqual(self.spawned[0][2], [name])
                self.assertEqual(state.evidence_owners(name), {state.OWNER_CHECK})
                self.assertNotIn(name, [p.name for p in d.glob("check-advisory-*.md")])

    def test_a_later_configuration_changes_no_row(self) -> None:
        for site in SITES:
            with self.subTest(site=site):
                self.leaf(site, "gemini")
                self.cfg.leaf_posture_reason = REASON
                d = self.checked()
                row = self.one(d, RAN)
                for change in (lambda: setattr(self.cfg, "leaf_posture_reason", LATER),
                               lambda: setattr(self.cfg, "leaf_posture_reason", ""),
                               lambda: self.leaf(site, "acme"), self.confined):
                    change()
                    assemble.assemble_summary(d, self.cfg)
                    self.assertEqual(self.rows(d), [row])

    def test_a_leaf_killed_mid_run_keeps_its_row_when_the_resume_refuses_it(self) -> None:
        for site in SITES:
            with self.subTest(site=site):
                self.cfg.leaf_posture_reason = REASON
                leaf = self.leaf(site, "gemini")
                d = self.killed(leaf)
                self.cfg.leaf_posture_reason = ""
                self.checked(d)
                self.refused(d, leaf, "posture_reason")
                self.one(d, RAN, json.dumps(REASON))

    def test_a_resume_keeps_the_row_of_a_leaf_it_skips_or_runs_confined(self) -> None:
        self.leaf("review", "gemini")
        self.cfg.advisory_leaves = [self.spec("lens", "generic")]
        d = self.killed("lens")          # the reviewer had filed its review by then
        self.confined()
        self.checked(d)
        self.assertEqual(self.ids(), ["lens"])
        self.assertIn("--setting-sources", self.spawned[0][1])
        rows = self.rows(d)
        self.assertEqual(len(rows), 2, rows)
        for text in ("Check's reviewer (", 'advisory "lens" ('):
            self.assertEqual(sum(text in row for row in rows), 1, rows)

    def test_a_leaf_run_unconfined_again_has_one_row_with_the_reason_in_force_then(self) -> None:
        for site in SITES:
            with self.subTest(site=site):
                self.cfg.leaf_posture_reason = REASON
                leaf = self.leaf(site, "gemini")
                d = self.killed(leaf)
                self.cfg.leaf_posture_reason = LATER
                self.checked(d)
                self.assertNotIn(REASON, self.one(d, RAN, json.dumps(LATER)))

    def test_a_leaf_it_cannot_be_written_for_is_not_spawned(self) -> None:
        # Resumed, so that what stands in its place is not cleared for a fresh Check: a directory,
        # a file that is no record, and one where the harness writes the new record first.
        for site, name in (("review", REVIEWER_RECORD), ("advisory", _advisory_record("lens"))):
            for place in (name, "a file", f".{name}.partial"):
                with self.subTest(site=site, place=place):
                    leaf = self.leaf(site, "gemini")
                    d = self.built()
                    self.drive(d, lambda: gates.run_gates(d, self.cfg))
                    if place == "a file":
                        (d / name).write_text("{", encoding="utf-8")
                    else:
                        (d / place / "in the way").mkdir(parents=True)
                    self.checked(d)
                    self.refused(d, leaf, name, "nothing in the bundle to say how")
                    if place.startswith("."):
                        self.assertEqual(self.rows(d), [])
                    else:
                        self.one(d, UNKNOWN)

    def test_one_that_cannot_be_read_says_its_leafs_confinement_is_not_known(self) -> None:
        for held in ("", "{", "[]", "{}", "null", '{"family": "gemini"}', '[{"family": "gemini"}]',
                     "[" * 100_000, None):
            for site, name, says in (("review", REVIEWER_RECORD, "Check's reviewer"), (
                    "advisory", _advisory_record("lens"), 'Check\'s advisory "lens"')):
                with self.subTest(held=(held or "a link to nothing")[:30], site=site):
                    self.leaf(site, "gemini")
                    d = self.checked()
                    self.assertEqual(self.records(d), [name])
                    if held is None:
                        (d / name).unlink()
                        (d / name).symlink_to(d / "nowhere")
                    else:
                        (d / name).write_text(held, encoding="utf-8")
                    assemble.assemble_summary(d, self.cfg)
                    self.assertNotIn(RAN, self.one(d, UNKNOWN, says, name))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root lists any directory")
    def test_a_bundle_that_cannot_be_listed_is_not_one_without_records(self) -> None:
        self.leaf("review", "gemini")
        d = self.checked()
        d.chmod(0o300)
        self.addCleanup(d.chmod, 0o700)
        with self.assertRaises(PermissionError):
            assemble.assemble_summary(d, self.cfg)

    def test_a_leaf_that_took_its_own_record_away_still_has_its_row(self) -> None:
        # Nothing keeps it from the bundle while it runs (what it does later is #1289's).
        for site in SITES:
            with self.subTest(site=site):
                self.does = {self.leaf(site, "gemini"): "erases"}
                self.one(self.checked(), RAN, json.dumps(REASON))

    def test_a_reason_cannot_break_out_of_its_row(self) -> None:
        self.cfg.leaf_posture_reason = "one\ntwo\u2028- [x] three <!-- four"
        self.leaf("review", "gemini")
        d = self.checked()
        self.assertIn("four", self.one(d, RAN))
        self.assertNotIn("<!-- four", (d / "SUMMARY.md").read_text(encoding="utf-8"))

    def test_an_iterate_archives_it_and_the_next_check_decides_again(self) -> None:
        for site, name in (("review", REVIEWER_RECORD), ("advisory", _advisory_record("lens"))):
            with self.subTest(site=site):
                self.cfg.leaf_posture_reason = REASON
                self.leaf(site, "gemini")
                d = self.checked()
                signoff.record(d / "SUMMARY.md", action="iterate-do", by="t", date="2026-01-01",
                               delta="again")
                self.drive(d, lambda: driver.advance(d, self.cfg))
                self.assertEqual(state.state(d), state.PLANNED)
                self.assertEqual(self.records(d), [])
                self.assertTrue((d / "iteration-v1" / name).is_file())
                self.confined()
                self.checked(self.rebuilt(d))
                self.assertEqual((len(self.spawned), self.rows(d)), (1, []))


class Afresh(_Check):
    """Records an earlier Check left at BUILT, where a hand took out the rest of it for a new gate
    run: `pdca run` starts a new Check there, and gets to its leaves."""

    def three(self) -> Path:
        """A bundle whose Check ran three leaves unconfined, one at a time or together."""
        self.cfg.leaf_posture_reason = REASON
        self.leaf("review", "gemini")
        self.cfg.advisory_leaves = [self.spec("lens", "generic"), self.spec("gone", "generic")]
        return self.checked()

    def left(self) -> Path:
        """One like that, back at BUILT: it holds the three records and nothing else of Check's."""
        d = self.three()
        self.assertEqual(self.records(d), sorted(
            [REVIEWER_RECORD, _advisory_record("lens"), _advisory_record("gone")]))
        for p in list(d.iterdir()):
            if state.evidence_owners(p.name) == {state.OWNER_CHECK} and not p.match(RECORDS):
                shutil.rmtree(p) if p.is_dir() else p.unlink()
        self.assertEqual(state.state(d), state.BUILT)
        return d

    def then_confined(self) -> None:
        self.confined()
        self.cfg.advisory_leaves.pop()   # `gone` is not configured any more

    def test_it_starts_with_none_of_an_earlier_ones(self) -> None:
        for width in (1, 0):
            for first in ("pdca run", "pdca gates"):
                with self.subTest(width=width, first=first):
                    self.cfg.check_leaf_concurrency = width
                    d = self.left()
                    self.then_confined()
                    if first == "pdca gates":   # …then `pdca run`, which resumes that Check
                        self.drive(d, lambda: gates.run_gates(d, self.cfg))
                        self.assertEqual(state.state(d), state.CHECKED)
                    self.checked(d)
                    self.assertEqual(sorted((i, held) for i, _argv, held in self.spawned),
                                     [("lens", []), ("reviewer", [])])
                    self.assertEqual((self.rows(d), self.records(d)), ([], []))

    def test_a_leaf_whose_earlier_record_stays_is_not_spawned(self) -> None:
        # A directory with something in it stands for a file that cannot be removed.
        for width in (1, 0):
            with self.subTest(width=width):
                self.cfg.check_leaf_concurrency = width
                d = self.left()
                stuck = d / _advisory_record("lens")
                stuck.unlink()
                (stuck / "in the way").mkdir(parents=True)
                self.then_confined()
                self.checked(d)
                self.assertEqual(self.ids(), ["reviewer"])   # the others' records went
                self.refused(d, "lens", stuck.name, "could not remove", "as this Check's",
                             "remove it by hand")
                self.assertIn(f"gates: {d.name} — could not remove {stuck.name}",
                              self.err.getvalue())
                self.one(d, UNKNOWN, '"lens"')
                self.assertEqual(self.records(d), [stuck.name])

    def test_anything_else_left_there_still_refuses_and_nothing_goes(self) -> None:
        d = self.left()
        (d / "check-review.md").write_text("a dead run's\n", encoding="utf-8")
        held = self.records(d)
        self.then_confined()
        self.spawned.clear()
        with self.assertRaises(gates.GateRunRefused):
            self.drive(d)
        self.assertIn('the bundle holds ["check-review.md"], which', self.err.getvalue())
        self.assertEqual((self.spawned, self.records(d)), ([], held))
        self.assertEqual(state.state(d), state.BUILT)

    def test_a_driver_gone_before_the_rows_leaves_no_bundle_held_over_them(self) -> None:
        # A dead gate run's record says what the bundle held (#1294). That the next one takes
        # these out on its way to its own rows is no change a row made.
        d = self.left()
        dead = unfinished.open_window(
            d, {p.name: do_safety._fingerprint(p) for p in d.iterdir()})
        dead._release()   # as the end of its process does
        with mock.patch.object(gates, "_Watch", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.drive(d)
        self.assertEqual((self.records(d), state.state(d)), ([], state.BUILT))
        self.then_confined()
        self.assertEqual(self.rows(self.checked(d)), [])

    def test_gates_run_again_over_a_finished_check_are_no_new_one(self) -> None:
        d = self.three()
        rows = self.rows(d)
        self.assertEqual(len(rows), 3, rows)
        self.then_confined()
        self.drive(d, lambda: gates.run_gates(d, self.cfg))
        assemble.assemble_summary(d, self.cfg)
        self.assertEqual(self.rows(d), rows)

    def test_a_close_or_a_halt_keeps_none_either(self) -> None:
        self.cfg.dependency_halt = True
        self.cfg.doctor_checks = [{"id": "protoc", "cmd": "false", "hint": "install it"}]
        for built in ({"hint": "duplicate"},
                      {"notes": "NEEDS-HUMAN external dependency: protoc — not here\n"}):
            with self.subTest(built):
                d = self.left()
                self.checked(self.rebuilt(d, **built))
                self.assertEqual((self.spawned, self.rows(d), self.records(d)), ([], [], []))


class Confined(_Check):
    def test_a_leaf_the_harness_confines_runs_and_gets_no_row(self) -> None:
        for reason in ("", REASON):
            self.cfg.leaf_posture_reason = reason
            for family, argv in (("claude", CLAUDE), ("", CLAUDE), ("codex", CODEX),
                                 ("generic", CLAUDE), ("other", CLAUDE), ("acme", CLAUDE)):
                for site in SITES:
                    with self.subTest(family=family, site=site, reason=reason):
                        leaf = self.leaf(site, family, argv)
                        d = self.checked()
                        self.assertEqual(self.ids(), [leaf], self.err.getvalue())
                        self.assertEqual((self.rows(d), self.records(d)), ([], []))


class DoctorRow(_Check):
    def configured(self, site: str, family: str, reason: str) -> None:
        """The same leaf, read from a pdca.toml: what doctor and Check are both given."""
        leaf = f'mode = "command"\nfamily = "{family}"\nargv = {json.dumps(UNCONFINED[family])}\n'
        reviewer, advisory = (leaf, "") if site == "review" else (
            'mode = "stub"\n', f'[[leaves.advisory]]\nid = "lens"\n{leaf}')
        accepted = f"[leaves.sandbox]\nposture_reason = {json.dumps(reason)}\n" if reason else ""
        (self.tmp / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n[leaves.builder]\nmode = "stub"\n'
            f"[leaves.reviewer]\n{reviewer}{accepted}{advisory}", encoding="utf-8")
        self.cfg = Config.load(self.tmp)

    def test_the_row_says_beforehand_what_check_does(self) -> None:
        for family in UNCONFINED:
            for site, role in (("review", "reviewer"), ("advisory", "advisory:lens")):
                for reason in ("", REASON):
                    with self.subTest(family=family, site=site, reason=reason):
                        self.configured(site, family, reason)
                        out = io.StringIO()
                        with redirect_stdout(out), redirect_stderr(self.err):
                            rc = doctor.run(self.cfg)
                        row = next(line for line in out.getvalue().splitlines()
                                   if f"reviewer sandbox posture ({role})" in line)
                        d = self.checked()
                        if reason:
                            self.assertEqual(row.split()[0], doctor.WARN)
                            self.assertIn(json.dumps(REASON), row)
                            self.assertNotIn("will not run it", row)
                            self.one(d, RAN)
                        else:
                            self.assertEqual((row.split()[0], rc), (doctor.MISSING, 1))
                            self.assertIn("Check will not run it", row)
                            self.assertIn("record why in [leaves.sandbox] posture_reason", row)
                            self.assertNotIn("cannot accept", row)
                            self.refused(d, "reviewer" if site == "review" else "lens")


if __name__ == "__main__":
    unittest.main()
