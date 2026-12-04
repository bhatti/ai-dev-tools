# SPDX-License-Identifier: LGPL-2.1-or-later
"""Library-wide checks for every skill in the sibling you-got-skills checkout.

What can be verified without an LLM: frontmatter that states a trigger, a size budget, README registration,
references that resolve, shared protocols that really reach the prompt through the real inliner, and a guard that
keeps private (employer/product) specifics out of the public library. Skipped when you-got-skills is not checked
out (set YGS_SKILLS_DIR to point at it).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from scripts.common.skills import inline_shared_refs

ROOT = Path(os.environ.get("YGS_SKILLS_DIR") or Path(__file__).resolve().parents[2] / "you-got-skills")
SKILLS_DIR = ROOT / "skills"
MAX_SKILL_LINES = 260
# Skills that predate the budget. A ceiling can only go down: the test fails when a skill fits the budget again
# (remove it here) or grows past its ceiling (move detail into references/ or shared/).
OVER_BUDGET = {"ygs-pr-audit": 572, "ygs-codebase-audit": 326, "ygs-analyze": 314, "ygs-implement": 274}
# Words that identify an employer, a product or an internal system. The library is public: port ideas, not names.
# Spelled in fragments so this file does not itself contain the names it forbids.
_PRIVATE = ("cri" "bl", "CRI" "BL-\\d", "ble" "at", "go" "atbot", "\\.cri" "bl\\.")
PRIVATE_TOKENS = re.compile("|".join(_PRIVATE), re.I)

pytestmark = pytest.mark.skipif(not SKILLS_DIR.is_dir(), reason="you-got-skills checkout not found")


def _names() -> list[str]:
    return sorted(p.name for p in SKILLS_DIR.glob("ygs-*") if (p / "SKILL.md").is_file())


def _read(name: str) -> str:
    return (SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "missing YAML frontmatter"
    return {k.strip(): v.strip().strip('"') for k, v in (line.split(":", 1) for line in m.group(1).splitlines() if ":" in line)}


def _internal(name: str) -> bool:
    """Formatter skills that scripts load directly and the model never selects."""
    return _frontmatter(_read(name)).get("disable-model-invocation") == "true"


@pytest.mark.parametrize("name", _names())
def test_frontmatter_states_the_trigger(name):
    fm = _frontmatter(_read(name))
    assert fm["name"] == name
    assert len(fm["description"]) <= 500
    if _internal(name):
        return
    assert fm["description"].startswith("Use when"), "description must state the triggering condition"
    assert not re.search(r"\b(step \d|then run|first,)", fm["description"], re.I), "description must not summarize the workflow"


@pytest.mark.parametrize("name", _names())
def test_size_budget(name):
    lines = _read(name).count("\n")
    ceiling = OVER_BUDGET.get(name, MAX_SKILL_LINES)
    assert lines <= ceiling, f"SKILL.md has {lines} lines (limit {ceiling}); move detail into references/ or shared/"
    if name in OVER_BUDGET:
        assert lines > MAX_SKILL_LINES, f"{name} fits the {MAX_SKILL_LINES}-line budget now; remove it from OVER_BUDGET"


@pytest.mark.parametrize("name", [n for n in _names() if not _internal(n)])
def test_registered_in_readme(name):
    assert f"`/{name}`" in (ROOT / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", _names())
def test_referenced_files_exist(name):
    base = SKILLS_DIR / name
    text = "\n".join(p.read_text(encoding="utf-8") for p in base.rglob("*.md"))
    for rel in set(re.findall(r"~/\.claude/skills/you-got-skills/(skills/[\w./-]+\.md)", text)):
        assert (ROOT / rel).is_file(), f"{name} references missing file {rel}"
    for rel in set(re.findall(r"`(references/[\w./-]+\.md)`", text)):
        assert (base / rel).is_file(), f"{name} points to missing {rel}"


@pytest.mark.parametrize("name", _names())
def test_every_shared_file_a_skill_names_reaches_the_prompt(installed_skills, name):
    """Headless runs only see what the inliner resolves from `Read \\`.../shared/x.md\\``; a bare mention is skipped."""
    text = _read(name)
    mentioned = set(re.findall(r"shared/([a-z0-9_-]+\.md)", text))
    resolved = inline_shared_refs(text)
    missing = sorted(f for f in mentioned if f"<!-- inlined from shared/{f} -->" not in resolved and f"(See inlined {f} above.)" not in resolved)
    assert not missing, f"{name} names shared files that never reach the prompt (use `Read ...`): {missing}"


def test_shared_files_are_each_used_by_a_skill():
    """A shared file nobody reads is dead weight."""
    corpus = "\n".join(p.read_text(encoding="utf-8") for p in ROOT.rglob("*.md") if "shared" not in p.parts)
    corpus += "\n".join(p.read_text(encoding="utf-8") for p in (SKILLS_DIR / "shared").glob("*.md"))
    for path in sorted((SKILLS_DIR / "shared").glob("*.md")):
        users = [m for m in re.findall(rf"shared/{re.escape(path.name)}", corpus)]
        assert users, f"shared/{path.name} is not referenced anywhere"


# Constructs that label a FINDING with a severity other than P1/P2/P3 (and QUESTION).
OLD_SEVERITY = re.compile(
    r"Severity:\*{0,2}\s*(?:MUST|SHOULD|MAY|CRITICAL|HIGH|MEDIUM|LOW|Critical|High|Medium|Low)\b"
    r"|\|\s*(?:MUST|SHOULD|MAY|CRITICAL)\s*\|"
    r"|\*\*(?:MUST|SHOULD|MAY)\*\*"
    r"|\b(?:MUST|SHOULD|MAY)[- ](?:level|severity)"
    r"|\b(?:flag(?:ged)?|report|rate|mark|treat)\b[^.\n]{0,40}\b(?:as|at)\s+(?:a\s+)?(?:MUST|SHOULD|MAY|CRITICAL|HIGH|MEDIUM)\b"
    r"|CRITICAL\s*(?:>|\||/)\s*HIGH|CRITICAL\s*\|\s*HIGH"
)
# Different domains that legitimately use these words: requirement wording (RFC 2119 in specs), and risk tiers.
OLD_SEVERITY_EXEMPT = {
    "shared/ears-patterns.md", "shared/risk-criteria.md", "shared/merge-queue-metrics.md",
    "ygs-refine-prd", "ygs-refine-trd", "ygs-refine-architecture", "ygs-estimate", "ygs-sprint-plan", "ygs-risk-scan",
}


def test_findings_use_only_the_p1_p3_scale():
    hits = []
    for path in sorted(SKILLS_DIR.rglob("*.md")):
        rel = path.relative_to(SKILLS_DIR).as_posix()
        if any(rel.startswith(e) for e in OLD_SEVERITY_EXEMPT):
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if OLD_SEVERITY.search(line):
                hits.append(f"{rel}:{lineno}")
    assert not hits, f"{len(hits)} finding-severity labels outside P1/P2/P3: {hits[:25]}"


def test_reviewer_stance_lives_only_in_the_scaffold():
    """The stance, verification and suppression text was copied into several skills; it is shared now."""
    for name in _names():
        text = _read(name)
        assert "## Reviewer stance" not in text, f"{name} restates the reviewer stance; Read shared/review-scaffold.md"
        assert "Hard suppression rules" not in text, f"{name} restates suppressions; they live in shared/review-signal-rules.md"


def test_no_private_specifics_in_the_public_library():
    hits = []
    for path in ROOT.rglob("*"):
        if path.is_file() and ".git" not in path.parts and path.suffix in {".md", ".yml", ".yaml", ".json", ".sh", ""}:
            for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if PRIVATE_TOKENS.search(line):
                    hits.append(f"{path.relative_to(ROOT)}:{lineno}")
    assert not hits, f"private specifics in a public library: {hits[:10]}"
