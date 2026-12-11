"""The rule that keeps private context out of what a leaf writes is where a leaf reads it
(issue #1142).

A leaf runs on the operator's machine and can see what no repository holds: local paths,
other checkouts, private repositories and instances. Briefs, notes, reviews, commit
messages and PR descriptions end up in the instance's records or on the target's host, so
whatever a leaf copies into them is published. Nothing scans for that; the rule is written
guidance, and it only works where the leaf reads it:

* the instance's shared context, ``AGENTS.md`` (codex) and ``CLAUDE.md`` (claude), which
  must say the same thing, since which one a leaf loads depends on its vendor;
* every role prompt, because a headless leaf does not start in the instance root and
  ``AGENTS.md`` renders only for an instance with a codex leaf. No role is exempt: the
  sizer's seams feed the splitter, ``split --accept`` files the splitter's child briefs as
  tracker issues, Act files reports in the tracker and upstream, and a sign-off note can
  end up in a PR description. A role prompt added later is held to the rule too.

This asserts the *property* per file, not one exact sentence, the way
``test_leaf_scratch_discipline.py`` does: the rule is named, it says what to leave out and
how a file is to be named, and it sits outside any ``{% if %}`` block so it renders for
every instance. It resolves each path posture-aware and runs in BOTH the template checkout
and a rendered instance.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[1]
AGENTS = TEMPLATE / "agents"

#: The copier answers that put a codex leaf in an instance; ``copier.yml`` renders
#: ``AGENTS.md`` exactly when one of them is ``codex``.
FAMILY_ANSWERS = ("builder_family", "reviewer_family", "interactive_family")

NAMED = re.compile(r"\*\*No private context\.\*\*")
#: A fenced block or an HTML comment is an example or a note, not an instruction: text in
#: it does not state the rule. (A fence nested in a longer fence is not told apart.)
FENCED = re.compile(r"(?ms)^(```|~~~).*?^\1[^\n]*$|<!--.*?-->")
#: What the rule tells a leaf to leave out: each file must name these, not only the title.
LEFT_OUT = (re.compile(r"(?i)\b(an)?other checkout\b"),
            re.compile(r"(?i)\bprivate repository or instance\b"),
            re.compile(r"(?i)\baccount\b"),
            re.compile(r"(?i)\bpersonal detail\b"))
#: The rule says how a file IS named, so a leaf does not read it as a ban on citing files.
PATH_IN_TARGET = re.compile(r"(?i)\bpath in the target\b|\bpath outside the target\b")


def shipped(directory: Path, stem: str) -> Path | None:
    """``<stem>.md.jinja`` in the template checkout, ``<stem>.md`` in a rendered instance;
    ``None`` when this instance does not ship the file."""
    return next((directory / n for n in (f"{stem}.md.jinja", f"{stem}.md")
                 if (directory / n).is_file()), None)


def block_at(text: str, offset: int) -> str:
    """The whitespace-normalized paragraph around ``offset``; a list item is a block of its
    own, so a rule written as one bullet is not merged with its neighbours."""
    start = max(text.rfind("\n\n", 0, offset) + 2, text.rfind("\n- ", 0, offset) + 1, 0)
    ends = [e for e in (text.find("\n\n", offset), text.find("\n- ", offset)) if e >= 0]
    return " ".join(text[start:min(ends, default=len(text))].split())


def inside_a_conditional(text: str, offset: int) -> bool:
    """True when ``offset`` falls inside a ``{% if %} … {% endif %}`` block: text there
    renders for only some instances, and the rule must reach every one."""
    head = text[:offset]
    return len(re.findall(r"{%-?\s*if\b", head)) > len(re.findall(r"{%-?\s*endif\b", head))


def rule_paragraphs(path: Path) -> list[str]:
    """Each paragraph that names the rule where every instance renders it. The conditional
    is judged at the rule's own name, not at the start of its paragraph: an ``{% if %}``
    opened on the line above, with no blank line between, would otherwise hide it."""
    text = FENCED.sub(lambda m: " " * len(m.group()), path.read_text(encoding="utf-8"))
    blocks = [block_at(text, m.start()) for m in NAMED.finditer(text)
              if not inside_a_conditional(text, m.start())]
    # A tag inside the block could put part of the rule under a condition, leaving only
    # its name unconditional: such a block does not count.
    return [block for block in blocks if "{%" not in block]


def role_prompts() -> list[Path]:
    """Every role prompt this checkout or instance ships, by either suffix."""
    return sorted(p for p in AGENTS.iterdir() if p.name.endswith((".md.jinja", ".md")))


def codex_leaf_rendered() -> bool | None:
    """Whether this instance was rendered with a codex leaf, from its copier answers;
    ``None`` when there are none to read under the default name (an instance may keep
    them elsewhere, ``copier copy --answers-file``)."""
    answers = TEMPLATE / ".copier-answers.yml"
    if not answers.is_file():
        return None
    said = dict(re.findall(r"(?m)^(\w+):\s*['\"]?([\w-]+)", answers.read_text(encoding="utf-8")))
    return any(said.get(key) == "codex" for key in FAMILY_ANSWERS)


class NoPrivateContextRule(unittest.TestCase):
    def assert_states_the_rule(self, path: Path) -> str:
        hits = rule_paragraphs(path)
        self.assertEqual(
            len(hits), 1,
            f"{path.name}: expected one 'No private context' paragraph outside any "
            f"{{% if %}} block, found {len(hits)}")
        for pattern in LEFT_OUT:
            self.assertRegex(
                hits[0], pattern,
                f"{path.name}: the rule is named but does not say what to leave out")
        self.assertRegex(
            hits[0], PATH_IN_TARGET,
            f"{path.name}: the rule does not say how a file is to be named, so it reads as "
            f"a ban on citing files at all")
        return hits[0]

    def test_every_role_prompt_states_the_rule_itself(self) -> None:
        prompts = role_prompts()
        self.assertGreaterEqual(len(prompts), 11, "role prompts are missing from agents/")
        for path in prompts:
            with self.subTest(agent=path.name):
                self.assert_states_the_rule(path)

    def test_a_fenced_example_does_not_state_the_rule(self) -> None:
        for quoted in ("```\n**No private context.** an example\n```\n",
                       "<!-- **No private context.** a note -->\n"):
            with self.subTest(quoted=quoted[:4]):
                self.assertEqual(
                    NAMED.findall(FENCED.sub(lambda m: " " * len(m.group()), quoted)), [])

    def test_the_shared_context_states_the_rule(self) -> None:
        claude = shipped(TEMPLATE, "CLAUDE")
        self.assertIsNotNone(claude, "CLAUDE.md is not shipped")
        said = self.assert_states_the_rule(claude)
        # Both audiences: what stays in the instance and what goes to the target's host.
        self.assertRegex(said, r"(?i)\btarget's host\b")
        self.assertRegex(said, r"(?i)\bthis repository's records\b")
        # The rule leaves a leaf its own work; without that it forbids the fix itself.
        self.assertRegex(said, r"(?i)\byours to write\b")

    def test_agents_md_and_claude_md_say_the_same(self) -> None:
        agents = shipped(TEMPLATE, "AGENTS")
        if agents is None:
            # Only an instance rendered with no codex leaf may lack it. The template
            # checkout, and an instance whose answers name a codex leaf, must ship it.
            self.assertFalse(
                (TEMPLATE / "CLAUDE.md.jinja").is_file(),
                "the template checkout does not ship AGENTS.md.jinja")
            self.assertIsNot(
                codex_leaf_rendered(), True,
                "AGENTS.md is missing, though the copier answers name a codex leaf")
            self.skipTest("no codex leaf in this instance's answers (or no answers under "
                          "the default name), so AGENTS.md is not expected")
        said = self.assert_states_the_rule(agents).removeprefix("- ")
        self.assertEqual(
            said, self.assert_states_the_rule(shipped(TEMPLATE, "CLAUDE")),
            "AGENTS.md and CLAUDE.md state the rule differently; which one a leaf loads "
            "depends on its vendor, so they must say the same")


if __name__ == "__main__":
    unittest.main()
