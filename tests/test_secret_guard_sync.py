"""Template-repo test: the secret guard an instance renders is the guard this repo runs.

The template ships verbatim copies of this repo's own secret guard (issue #1139): the
activation script and the pre-commit config it installs. #972 moved the root guard to v11
but left the template on v10, so every instance rendered or updated from 0.60 got the older
guard. Each template copy must stay byte-identical to its root file, so a change to a root
guard file that is not carried to the template fails here, as `test_workflows` does for
action pins.

- The pair list is literal, with no glob or discovery: a renamed or deleted file fails
  instead of quietly dropping out.
- A missing or unreadable file fails, whether or not its copy has an exception: it is
  drift, not "nothing to check".
- A deliberate divergence goes into EXCEPTIONS with its reason; that is the only escape.
  It waives a content difference and nothing else, and an entry whose copy matches the
  root again fails until it is removed, so it cannot hide a later, unintended drift.

Reads the repo's files only (the self-checks below write a scratch tree); no copier, no
network, no git.
Run with: python -m unittest tests.test_secret_guard_sync
"""

from __future__ import annotations

import re
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]

# (root file, template copy), relative to the repo root.
PAIRS: tuple[tuple[str, str], ...] = (
    (".secret-guard/activate.sh", "template/.secret-guard/activate.sh"),
    (".pre-commit-config.yaml", "template/.pre-commit-config.yaml"),
)

# Template copy -> why its content may differ from its root file. Empty: none may.
EXCEPTIONS: dict[str, str] = {}

MARK = re.compile(rb"# secret-guard managed hook (v\d+)")


def mark(data: bytes) -> str:
    """The `managed hook vN` version a guard file carries, or a note that it has none."""
    found = MARK.search(data)
    return found.group(1).decode("ascii") if found else "no managed-hook mark"


def drift(root: Path, pair: tuple[str, str], exceptions: Mapping[str, str]) -> str | None:
    """Why the template copy in `pair` breaks the invariant, or None when it holds.

    Both files are read before `exceptions` is consulted, so an exception never covers a
    file that is missing or cannot be read: it waives a content difference only.
    """
    src, dst = pair
    data = {}
    for rel in pair:
        try:
            data[rel] = (root / rel).read_bytes()
        except OSError as exc:
            return f"{rel}: cannot read ({type(exc).__name__}: {exc})"
    same = data[src] == data[dst]
    if dst in exceptions:
        return f"{dst} matches {src} again; remove its EXCEPTIONS entry" if same else None
    if same:
        return None
    if MARK.search(data[src]) or MARK.search(data[dst]):
        return f"{dst} differs from {src} (template {mark(data[dst])}, root {mark(data[src])})"
    return f"{dst} differs from {src}"


def exception_problems(exceptions: Mapping[str, str]) -> list[str]:
    """What is wrong with the exception entries: each names a listed copy and a reason."""
    copies = {dst for _src, dst in PAIRS}
    out = []
    for dst, reason in exceptions.items():
        if dst not in copies:
            out.append(f"{dst}: not a template copy listed in PAIRS")
        if not reason.strip():
            out.append(f"{dst}: no reason given")
    return out


def refusing(denied: Path) -> AbstractContextManager[object]:
    """Reading `denied` raises PermissionError, as for a file that exists but is unreadable."""
    real = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        if path == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    return mock.patch.object(Path, "read_bytes", read_bytes)


class SecretGuardSync(unittest.TestCase):
    """This repository's guard files."""

    def test_template_copies_match_the_root(self) -> None:
        for pair in PAIRS:
            with self.subTest(pair[1]):
                problem = drift(REPO, pair, EXCEPTIONS)
                if problem is not None:
                    self.fail(problem)

    def test_exceptions_name_a_listed_copy_with_a_reason(self) -> None:
        self.assertEqual(exception_problems(EXCEPTIONS), [])


class DriftCases(unittest.TestCase):
    """The checks above on scratch trees, so each failure they promise can be seen."""

    GUARD = (".secret-guard/activate.sh", "template/.secret-guard/activate.sh")
    OTHER = ("config.yaml", "template/config.yaml")  # a pair with no version mark
    EXCEPTED = {GUARD[1]: "a deliberate divergence"}

    def tree(self, pair: tuple[str, str], root: bytes | None, template: bytes | None) -> Path:
        """A scratch repo root holding `pair`; a side given as None is missing."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        for rel, data in zip(pair, (root, template)):
            if data is not None:
                (base / rel).parent.mkdir(parents=True, exist_ok=True)
                (base / rel).write_bytes(data)
        return base

    def test_equal_copies_pass(self) -> None:
        self.assertIsNone(drift(self.tree(self.GUARD, b"same\n", b"same\n"), self.GUARD, {}))

    def test_a_difference_names_both_files_and_any_guard_version(self) -> None:
        base = self.tree(self.GUARD, b'mark="# secret-guard managed hook v11"\n',
                         b'mark="# secret-guard managed hook v10"\n')
        self.assertEqual(drift(base, self.GUARD, {}),
                         "template/.secret-guard/activate.sh differs from "
                         ".secret-guard/activate.sh (template v10, root v11)")
        base = self.tree(self.OTHER, b"files: '(?i)x'\n", b"files: 'x'\n")
        self.assertEqual(drift(base, self.OTHER, {}),
                         "template/config.yaml differs from config.yaml")

    def test_an_exception_waives_only_a_content_difference(self) -> None:
        base = self.tree(self.GUARD, b"root\n", b"template\n")
        self.assertIsNone(drift(base, self.GUARD, self.EXCEPTED))
        base = self.tree(self.GUARD, b"same\n", b"same\n")
        self.assertEqual(drift(base, self.GUARD, self.EXCEPTED),
                         "template/.secret-guard/activate.sh matches "
                         ".secret-guard/activate.sh again; remove its EXCEPTIONS entry")

    def test_a_missing_file_fails_even_when_excepted(self) -> None:
        for side, rel in enumerate(self.GUARD):
            for exceptions in ({}, self.EXCEPTED):
                with self.subTest(rel, excepted=bool(exceptions)):
                    files: list[bytes | None] = [b"root\n", b"template\n"]
                    files[side] = None
                    got = drift(self.tree(self.GUARD, *files), self.GUARD, exceptions)
                    self.assertRegex(got or "",
                                     rf"^{re.escape(rel)}: cannot read \(FileNotFoundError: ")

    def test_an_unreadable_file_fails_even_when_excepted(self) -> None:
        for rel in self.GUARD:
            for exceptions in ({}, self.EXCEPTED):
                with self.subTest(rel, excepted=bool(exceptions)):
                    base = self.tree(self.GUARD, b"root\n", b"template\n")
                    with refusing(base / rel):
                        got = drift(base, self.GUARD, exceptions)
                    self.assertTrue((base / rel).is_file())
                    self.assertRegex(got or "",
                                     rf"^{re.escape(rel)}: cannot read \(PermissionError: ")

    def test_the_repository_check_fails_on_an_unreadable_excepted_copy(self) -> None:
        """#1139's first review: an exception plus a refused read passed every check."""
        dst = PAIRS[0][1]
        result = unittest.TestResult()
        with mock.patch.dict(EXCEPTIONS, {dst: "a deliberate divergence"}), \
                refusing(REPO / dst):
            SecretGuardSync("test_template_copies_match_the_root").run(result)
        failed = [text for _case, text in result.failures]
        self.assertTrue(any(f"{dst}: cannot read (PermissionError: " in t for t in failed),
                        failed)

    def test_an_exception_needs_a_listed_copy_and_a_reason(self) -> None:
        self.assertEqual(exception_problems({"template/moved.sh": "why", PAIRS[1][1]: " "}),
                         ["template/moved.sh: not a template copy listed in PAIRS",
                          "template/.pre-commit-config.yaml: no reason given"])
        self.assertEqual(exception_problems({PAIRS[1][1]: "the template must differ"}), [])


if __name__ == "__main__":
    unittest.main()
