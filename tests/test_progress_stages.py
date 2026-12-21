"""Tests for scripts/common/progress/stages.py: ticket -> stage from lane, linked PRs and blocked flag.

Rules (spec): done lane = Done; a linked open PR with any human review activity or a review lane = In review;
a linked open PR = PR open; in-progress lane = In progress; pending lane = Planned; nothing known = None (shown as "—").
"""

from scripts.common.progress import stages

S = stages.STAGES


def issue(key="A-1", lane="pending", **kw):
    return {"key": key, "lane": lane, **kw}


def pr(title="A-1 fix", branch="feature/x", reviewers=0, **kw):
    return {"title": title, "branch": branch, "signals": {"reviewers_human": reviewers}, **kw}


def test_stage_names_are_five_ordered():
    assert S == ["Planned", "In progress", "PR open", "In review", "Done"]


def test_pending_is_planned():
    assert stages.stage_of(issue(lane="pending"), []) == "Planned"


def test_in_progress_without_pr():
    assert stages.stage_of(issue(lane="in_progress"), []) == "In progress"


def test_linked_pr_by_key_in_title():
    assert stages.stage_of(issue(lane="in_progress"), [pr(title="A-1 add thing")]) == "PR open"


def test_linked_pr_by_key_in_branch():
    assert stages.stage_of(issue(lane="in_progress"), [pr(title="x", branch="bugfix/A-1-thing")]) == "PR open"


def test_key_must_match_whole_token():
    assert stages.stage_of(issue(key="A-1", lane="in_progress"), [pr(title="A-12 other")]) == "In progress"


def test_pr_with_human_reviewer_is_in_review():
    assert stages.stage_of(issue(lane="in_progress"), [pr(reviewers=1)]) == "In review"


def test_review_lane_is_in_review_even_without_pr():
    assert stages.stage_of(issue(lane="review"), []) == "In review"


def test_done_lane_wins_over_open_pr():
    assert stages.stage_of(issue(lane="done"), [pr()]) == "Done"


def test_unknown_lane_is_none_not_planned():
    assert stages.stage_of(issue(lane=None), []) is None


def test_github_number_key_links_by_hash_reference():
    assert stages.stage_of(issue(key="#42", lane="in_progress"), [pr(title="Fix thing (#42)")]) == "PR open"


def test_rows_carry_blocked_and_link():
    rows = stages.tracker_rows([issue(lane="in_progress", is_blocked=True, summary="s", url="https://x.test/A-1")], [])
    assert rows == [{"key": "A-1", "title": "s", "stage": "In progress", "blocked": True, "url": "https://x.test/A-1"}]


def test_rows_exclude_subtasks_and_done_by_default_order():
    rows = stages.tracker_rows(
        [issue("A-2", "done", summary="d"), issue("A-3", "pending", summary="p", is_subtask=True), issue("A-1", "in_progress", summary="i")], [])
    assert [r["key"] for r in rows] == ["A-1", "A-2"]   # subtask dropped; open work before finished work


def test_needs_review_rows_oldest_first_with_ci_and_approvals():
    prs = [
        {"id": 2, "title": "B", "author": "bo", "age_hours": 5, "reviewers": ["r"], "ci_status": "pass", "has_approval": True, "approval_count": 1, "url": "u2"},
        {"id": 1, "title": "A", "author": "al", "age_hours": 50, "reviewers": [], "url": "u1"},
    ]
    rows = stages.needs_review_rows(prs)
    assert [r["id"] for r in rows] == [1, 2]
    assert rows[0]["ci"] is None and rows[0]["approvals"] is None and rows[0]["waiting_on"] == []
    assert rows[1]["ci"] == "pass" and rows[1]["approvals"] == 1


def test_bitbucket_approvals_come_from_signals_when_present():
    prs = [{"id": 1, "title": "A", "author": "al", "age_hours": 1, "reviewers": ["r"], "approval_count": 0, "signals": {"approvers": ["r"]}}]
    assert stages.needs_review_rows(prs)[0]["approvals"] == 1


def test_bitbucket_bulk_zero_approvals_is_unknown_not_zero():
    prs = [{"id": 1, "title": "A", "author": "al", "age_hours": 1, "reviewers": ["r"], "approval_count": 0}]
    assert stages.needs_review_rows(prs)[0]["approvals"] is None


def test_waiting_on_excludes_approvers():
    prs = [{"id": 1, "title": "A", "author": "al", "age_hours": 1, "reviewers": ["r", "s"], "signals": {"approvers": ["r"]}}]
    assert stages.needs_review_rows(prs)[0]["waiting_on"] == ["s"]
