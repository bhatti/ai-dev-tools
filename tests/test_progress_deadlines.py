"""Tests for scripts/common/progress/deadlines.py: open tickets with a due date, soonest first, with the org's own labels as pills.

Spec: done tickets and sub-tasks are left out; a ticket without a due date is not listed (nothing to count down to); overdue sorts
before upcoming; pill names come from DEADLINE_LABELS ("label" or "label:kind"), never from code.
"""

from datetime import date

from scripts.common.progress import deadlines

TODAY = date(2026, 12, 21)


def issue(key, due, lane="in_progress", labels=(), **kw):
    return {"key": key, "summary": f"s {key}", "due_date": due, "lane": lane, "labels": list(labels), "url": f"https://j.test/{key}", **kw}


def test_parse_labels_with_and_without_kind():
    assert deadlines.parse_labels("Vulnerability:vuln, CFD:cfd,security") == {
        "vulnerability": ("Vulnerability", "vuln"), "cfd": ("CFD", "cfd"), "security": ("security", "neutral")}


def test_parse_labels_empty_and_none():
    assert deadlines.parse_labels("") == {} and deadlines.parse_labels(None) == {}


def test_unknown_pill_kind_is_neutral():
    assert deadlines.parse_labels("x:nonsense") == {"x": ("x", "neutral")}


def test_rows_are_soonest_first_overdue_before_upcoming():
    rows = deadlines.rows([issue("A-2", "2027-01-20"), issue("A-1", "2026-11-09"), issue("A-3", "2026-12-25")], TODAY, {})
    assert [r["key"] for r in rows] == ["A-1", "A-3", "A-2"]


def test_done_subtask_and_undated_are_left_out():
    rows = deadlines.rows([issue("A-1", "2026-12-25", lane="done"), issue("A-2", "2026-12-25", is_subtask=True), issue("A-3", None), issue("A-4", "2026-12-25")], TODAY, {})
    assert [r["key"] for r in rows] == ["A-4"]


def test_malformed_due_date_is_left_out_not_zero_days():
    assert deadlines.rows([issue("A-1", "someday")], TODAY, {}) == []


def test_pill_comes_from_the_orgs_labels_case_insensitively():
    labels = deadlines.parse_labels("Vulnerability:vuln")
    rows = deadlines.rows([issue("A-1", "2026-12-25", labels=["vulnerability", "other"])], TODAY, labels)
    assert rows[0]["pill"] == ("vuln", "Vulnerability")


def test_no_matching_label_means_no_pill():
    assert deadlines.rows([issue("A-1", "2026-12-25", labels=["x"])], TODAY, deadlines.parse_labels("y"))[0]["pill"] is None
