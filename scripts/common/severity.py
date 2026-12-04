"""Severity: the one place that decides what a "major issue" is.

AI review findings carry ``severity`` ``P1 | P2 | P3 | QUESTION`` (``findings.json``). P1 blocks the merge, P2 is a real
defect or maintenance risk, P3 is an optional improvement, and QUESTION is an unproven claim, not a severity. A finding with
``in_pr`` false is an adjacent issue: it never counts. "Major" means P1 only.

Human and bot review comments on a PR carry free text, so :func:`comment_severity` parses the markers other reviewers and
bots really use (``[critical]``, ``**Major**``, ``Severity: High``, 🔴/🟠, ``P0``/``P1``, a line starting ``Critical:``);
any of them is a P1.
"""

from __future__ import annotations

import re

LEVELS = ("P1", "P2", "P3")
QUESTION = "QUESTION"
_ALLOWED = (*LEVELS, QUESTION)
ORDER = _ALLOWED   # display order, most severe first
EMOJI = {"P1": "🔴", "P2": "🟡", "P3": "⚪", QUESTION: "❓"}

_BLOCKER = r"(?:critical|blocker)"
_MAJOR = r"(?:high|major)"


def _markers(word: str, emoji: str, pnum: str) -> re.Pattern:
    sep = r"(?::|\s[-–—]\s)"   # "Critical: x" / "Critical - x", but not "High-level" or "high-risk"
    return re.compile(
        rf"severity\W{{0,3}}{word}\b"                       # Severity: High
        rf"|\[{word}\]|\*\*{word}\*\*|__{word}__"          # [critical] **Major**
        rf"|(?:^|\n)\s*(?:#+\s*|[-*]\s*)?{emoji}\s*(?:{word}\b|potential issue)"   # a line starting "🔴 Critical"
        rf"|(?:^|\n)\s*[\[(]?{pnum}\b\s*[\]):\-–—]"      # a line starting "P0:" / "[P1]"
        rf"|\b{pnum}\s*[\]):]"                              # "(P1)" / "P0:" inline
        rf"|(?:^|\n)\s*(?:#+\s*|[-*]\s*)?{word}\s*{sep}"   # line starting "Critical:"
        rf"|(?:^|\n)\s*#+\s*{word}\s*(?:\n|$)",           # a heading that is just the level
        re.IGNORECASE,
    )


_BLOCKER_RE = _markers(_BLOCKER, "🔴", "P0")
_MAJOR_RE = _markers(_MAJOR, "🟠", "P1")


def count_findings(findings: list[dict] | None) -> dict[str, int]:
    """Counts for a ``findings`` list: ``p1, p2, p3, questions, total`` and ``major`` (= p1).

    Adjacent issues (``in_pr`` false) are skipped entirely. A missing or unknown ``severity`` raises ``ValueError``."""
    counts = {"p1": 0, "p2": 0, "p3": 0, "questions": 0}
    total = 0
    for finding in findings or []:
        severity = finding.get("severity")
        if severity not in _ALLOWED:
            raise ValueError(f"unknown finding severity {severity!r}; allowed: {', '.join(_ALLOWED)}")
        if finding.get("in_pr") is False:
            continue
        total += 1
        counts["questions" if severity == QUESTION else severity.lower()] += 1
    counts["total"] = total
    counts["major"] = counts["p1"]
    return counts


def comment_severity(body: str) -> str:
    """``"P1"`` when a human or bot review comment's text flags a blocking issue, else ``""``."""
    body = body or ""
    return "P1" if _BLOCKER_RE.search(body) or _MAJOR_RE.search(body) else ""
