"""Tests for scripts/common/severity.py."""

from __future__ import annotations

import pytest

from scripts.common import severity as sv


class TestCountFindings:
    def test_counts_by_level(self):
        f = [{"severity": "P1"}, {"severity": "P1"}, {"severity": "P2"}, {"severity": "P3"}, {"severity": "QUESTION"}]
        assert sv.count_findings(f) == {"p1": 2, "p2": 1, "p3": 1, "questions": 1, "total": 5, "major": 2}

    def test_question_is_not_a_severity_and_never_major(self):
        c = sv.count_findings([{"severity": "QUESTION"}, {"severity": "QUESTION"}])
        assert (c["questions"], c["major"], c["p1"], c["total"]) == (2, 0, 0, 2)

    def test_adjacent_findings_are_excluded_from_every_count(self):
        c = sv.count_findings([{"severity": "P1", "in_pr": False}, {"severity": "QUESTION", "in_pr": False}, {"severity": "P2"}])
        assert c == {"p1": 0, "p2": 1, "p3": 0, "questions": 0, "total": 1, "major": 0}

    def test_in_pr_true_or_absent_counts(self):
        assert sv.count_findings([{"severity": "P1", "in_pr": True}, {"severity": "P1"}])["major"] == 2

    @pytest.mark.parametrize("bad", ["CRITICAL", "HIGH", "MEDIUM", "LOW", "p1", "weird", "", None])
    def test_unknown_severity_raises_with_allowed_values(self, bad):
        with pytest.raises(ValueError, match="P1, P2, P3, QUESTION"):
            sv.count_findings([{"severity": bad}])

    def test_missing_severity_raises(self):
        with pytest.raises(ValueError):
            sv.count_findings([{}])

    @pytest.mark.parametrize("empty", [None, []])
    def test_empty(self, empty):
        assert sv.count_findings(empty) == {"p1": 0, "p2": 0, "p3": 0, "questions": 0, "total": 0, "major": 0}

    def test_levels(self):
        assert sv.LEVELS == ("P1", "P2", "P3")


class TestCommentSeverity:
    @pytest.mark.parametrize("body,expected", [
        ("Severity: Critical — SQL injection", "P1"),
        ("[BLOCKER] leaks the token", "P1"),
        ("**Critical**: race in the cache", "P1"),
        ("🔴 Potential issue: nil deref", "P1"),
        ("🔴 Critical: leaks the token", "P1"),
        ("P0: data loss", "P1"),
        ("[P0] data loss", "P1"),
        ("Critical: this deletes rows", "P1"),
        ("## Major\nunbounded retry", "P1"),
        ("severity - high", "P1"),
        ("🟠 Major: missing auth check", "P1"),
        ("(P1) regression", "P1"),
        ("High - missing validation", "P1"),
        ("[high] timeout is 0", "P1"),
    ])
    def test_markers(self, body, expected):
        assert sv.comment_severity(body) == expected

    @pytest.mark.parametrize("body", [
        "High-level overview of the changes", "Looks good 🔴 CI is red", "see P1 ticket", "high-risk area, be careful", "🟠 build is slow",
        "LGTM", "", "this is on the critical path, fine", "high five", "a major refactor, nice", "nit: rename",
        "Looks good, maybe P2 follow-up", "criticality is low",
    ])
    def test_ordinary_prose_is_not_flagged(self, body):
        assert sv.comment_severity(body) == ""

    def test_any_marker_is_p1(self):
        assert sv.comment_severity("[critical] and also [high]") == "P1"
