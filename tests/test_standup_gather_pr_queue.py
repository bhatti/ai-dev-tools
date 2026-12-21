"""Tests for gather_pr_queue — tracker selection and signals.json fast-path."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts.standup.gather_gh import _compute_gh_ci_status
from scripts.standup.gather_pr_queue import (
    _gather_github,
    _gather_jira,
    _get_sprint_issues_with_ids,
)


# ---------------------------------------------------------------------------
# _get_sprint_issues_with_ids — signals.json fast-path
# ---------------------------------------------------------------------------

def test_get_sprint_info_reads_signals_json(tmp_path):
    """When signals.json exists with issues including numeric id, use it directly."""
    signals = {
        "sprint": {"name": "Chupacabra 379"},
        "issues": [
            {"key": "PROJ-100", "id": "100001", "summary": "do stuff", "status": "In Progress"},
            {"key": "PROJ-101", "id": "100002", "summary": "more stuff", "status": "In Review"},
        ],
    }
    (tmp_path / "signals.json").write_text(json.dumps(signals))

    issues, name = _get_sprint_issues_with_ids({}, workspace_dir=tmp_path)

    assert {i["key"] for i in issues} == {"PROJ-100", "PROJ-101"}
    assert all(i.get("id") for i in issues), "numeric id required"
    assert name == "Chupacabra 379"


def test_get_sprint_info_falls_back_when_signals_empty(tmp_path):
    """When signals.json has no issues, fall back to Jira API."""
    signals = {"sprint": {"name": "Sprint 1"}, "issues": []}
    (tmp_path / "signals.json").write_text(json.dumps(signals))

    with patch("scripts.standup.gather_pr_queue.get_active_sprints") as mock_sprints, \
         patch("scripts.standup.gather_pr_queue.get_sprint_issues") as mock_issues:
        mock_sprints.return_value = [{"id": 42, "name": "Sprint 1"}]
        mock_issues.return_value = [
            {"key": "PROJ-200", "id": "200001", "fields": {"summary": "s", "status": {"name": "Open"}}},
            {"key": "PROJ-201", "id": "200002", "fields": {"summary": "t", "status": {"name": "Open"}}},
        ]

        issues, name = _get_sprint_issues_with_ids({}, workspace_dir=tmp_path)

    assert {i["key"] for i in issues} == {"PROJ-200", "PROJ-201"}
    assert name == "Sprint 1"
    mock_sprints.assert_called_once()


def test_get_sprint_info_falls_back_when_no_signals_file(tmp_path):
    """When signals.json doesn't exist, fall back to Jira API."""
    with patch("scripts.standup.gather_pr_queue.get_active_sprints") as mock_sprints, \
         patch("scripts.standup.gather_pr_queue.get_sprint_issues") as mock_issues:
        mock_sprints.return_value = [{"id": 7, "name": "Sprint X"}]
        mock_issues.return_value = [
            {"key": "PROJ-999", "id": "999001", "fields": {"summary": "x", "status": {"name": "In Progress"}}},
        ]

        issues, name = _get_sprint_issues_with_ids({}, workspace_dir=tmp_path)

    assert any(i["key"] == "PROJ-999" for i in issues)
    assert name == "Sprint X"


def test_get_sprint_info_returns_empty_when_no_sprints_and_no_open_issues(tmp_path):
    """No sprints and no open issues → empty list."""
    with patch("scripts.standup.gather_pr_queue.get_active_sprints") as mock_sprints, \
         patch("scripts.standup.gather_pr_queue.search_open_issues") as mock_search:
        mock_sprints.return_value = []
        mock_search.return_value = []
        issues, name = _get_sprint_issues_with_ids({}, workspace_dir=tmp_path)

    assert issues == []
    assert name == ""


def test_get_sprint_info_falls_back_to_open_issues_when_no_sprint_keys(tmp_path):
    """When sprint has no issues, fall back to search_open_issues."""
    with patch("scripts.standup.gather_pr_queue.get_active_sprints") as mock_sprints, \
         patch("scripts.standup.gather_pr_queue.get_sprint_issues") as mock_sprint_issues, \
         patch("scripts.standup.gather_pr_queue.search_open_issues") as mock_search:
        mock_sprints.return_value = []
        mock_sprint_issues.return_value = []
        mock_search.return_value = [
            {"key": "PROJ-500", "id": "500001", "fields": {"summary": "a", "status": {"name": "Open"}}},
            {"key": "PROJ-501", "id": "500002", "fields": {"summary": "b", "status": {"name": "Open"}}},
        ]

        issues, name = _get_sprint_issues_with_ids({}, workspace_dir=tmp_path)

    assert any(i["key"] == "PROJ-500" for i in issues)
    assert any(i["key"] == "PROJ-501" for i in issues)


# ---------------------------------------------------------------------------
# Tracker selection (main logic)
# ---------------------------------------------------------------------------

def test_main_selects_jira_tracker(tmp_path, monkeypatch):
    """DEFAULT_TRACKER=jira routes to _gather_jira."""
    monkeypatch.setenv("DEFAULT_TRACKER", "jira")
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setenv("JIRA_BASE_URL", "https://jira.example.com")
    monkeypatch.setenv("JIRA_PROJECT", "PROJ")

    with patch("scripts.standup.gather_pr_queue._gather_jira") as mock_jira, \
         patch("scripts.standup.gather_pr_queue._gather_github") as mock_gh:
        mock_jira.return_value = {"sprint": "S1", "pr_count": 0, "prs": []}

        from scripts.standup.gather_pr_queue import main
        main()

    mock_jira.assert_called_once()
    mock_gh.assert_not_called()


def test_main_selects_github_tracker(tmp_path, monkeypatch):
    """DEFAULT_TRACKER=github routes to _gather_github."""
    monkeypatch.setenv("DEFAULT_TRACKER", "github")
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setenv("GH_ORG", "myorg")
    monkeypatch.setenv("GH_REPO", "myrepo")

    with patch("scripts.standup.gather_pr_queue._gather_jira") as mock_jira, \
         patch("scripts.standup.gather_pr_queue._gather_github") as mock_gh:
        mock_gh.return_value = {"sprint": "myorg/myrepo", "pr_count": 0, "prs": []}

        from scripts.standup.gather_pr_queue import main
        main()

    mock_gh.assert_called_once()
    mock_jira.assert_not_called()


def test_main_infers_jira_from_env(tmp_path, monkeypatch):
    """When DEFAULT_TRACKER unset, infer jira from JIRA_BASE_URL+JIRA_PROJECT."""
    monkeypatch.delenv("DEFAULT_TRACKER", raising=False)
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setenv("JIRA_BASE_URL", "https://jira.example.com")
    monkeypatch.setenv("JIRA_PROJECT", "PROJ")

    with patch("scripts.standup.gather_pr_queue._gather_jira") as mock_jira, \
         patch("scripts.standup.gather_pr_queue._gather_github") as mock_gh:
        mock_jira.return_value = {"sprint": "S1", "pr_count": 0, "prs": []}

        from scripts.standup.gather_pr_queue import main
        main()

    mock_jira.assert_called_once()
    mock_gh.assert_not_called()


def test_main_infers_github_from_env(tmp_path, monkeypatch):
    """When DEFAULT_TRACKER unset and no Jira config, infer github."""
    monkeypatch.delenv("DEFAULT_TRACKER", raising=False)
    monkeypatch.delenv("JIRA_BASE_URL", raising=False)
    monkeypatch.delenv("JIRA_PROJECT", raising=False)
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setenv("GH_ORG", "myorg")
    monkeypatch.setenv("GH_REPO", "myrepo")

    with patch("scripts.standup.gather_pr_queue._gather_jira") as mock_jira, \
         patch("scripts.standup.gather_pr_queue._gather_github") as mock_gh:
        mock_gh.return_value = {"sprint": "myorg/myrepo", "pr_count": 0, "prs": []}

        from scripts.standup.gather_pr_queue import main
        main()

    mock_gh.assert_called_once()
    mock_jira.assert_not_called()


# ---------------------------------------------------------------------------
# _gather_jira — dev-status API integration
# ---------------------------------------------------------------------------

@patch("scripts.standup.gather_pr_queue._get_prs_for_issue")
@patch("scripts.standup.gather_pr_queue._get_sprint_issues_with_ids")
def test_gather_jira_uses_dev_status_api(mock_sprint, mock_prs, tmp_path):
    """_gather_jira calls dev-status API per issue and collects OPEN PRs."""
    mock_sprint.return_value = (
        [{"key": "PROJ-100", "id": "100001", "summary": "do stuff", "status": "In Progress"}],
        "Sprint 1",
    )
    mock_prs.return_value = [
        {
            "id": "43677",
            "name": "PROJ-100: Fix thing",
            "status": "OPEN",
            "url": "https://bitbucket.org/myorg/myrepo/pull-requests/43677",
            "author": {"name": "Ann Lee"},
            "reviewers": [
                {"name": "Alice", "approved": True},
                {"name": "Bob", "approved": False},
            ],
        }
    ]

    config = {
        "JIRA_BASE_URL": "https://jira.example.com",
        "JIRA_PROJECT": "PROJ",
        "JIRA_EMAIL": "user@example.com",
        "JIRA_API_TOKEN": "token",
        "BITBUCKET_WORKSPACE": "myorg",
        "BITBUCKET_REPO": "myrepo",
    }
    result = _gather_jira(config, workspace_dir=tmp_path)

    assert result["pr_count"] == 1
    assert result["prs"][0]["id"] == "43677"
    assert result["prs"][0]["jira_key"] == "PROJ-100"
    assert result["prs"][0]["approved_by"] == ["Alice"]
    assert result["prs"][0]["reviewers"] == ["Bob"]


@patch("scripts.standup.gather_pr_queue._get_prs_for_issue")
@patch("scripts.standup.gather_pr_queue._get_sprint_issues_with_ids")
def test_gather_jira_filters_non_open_prs(mock_sprint, mock_prs, tmp_path):
    """Only OPEN PRs are included; MERGED and DECLINED are excluded."""
    mock_sprint.return_value = (
        [{"key": "PROJ-100", "id": "100001", "summary": "s", "status": "Done"}],
        "Sprint 1",
    )
    mock_prs.return_value = [
        {"id": "1", "name": "PR1", "status": "OPEN", "url": "", "author": {"name": "A"}, "reviewers": []},
        {"id": "2", "name": "PR2", "status": "MERGED", "url": "", "author": {"name": "B"}, "reviewers": []},
        {"id": "3", "name": "PR3", "status": "DECLINED", "url": "", "author": {"name": "C"}, "reviewers": []},
    ]

    config = {"JIRA_BASE_URL": "https://x", "JIRA_PROJECT": "PROJ", "JIRA_EMAIL": "u", "JIRA_API_TOKEN": "t"}
    result = _gather_jira(config, workspace_dir=tmp_path)

    assert result["pr_count"] == 1
    assert result["prs"][0]["id"] == "1"


@patch("scripts.standup.gather_pr_queue._get_prs_for_issue")
@patch("scripts.standup.gather_pr_queue._get_sprint_issues_with_ids")
def test_gather_jira_deduplicates_prs_across_issues(mock_sprint, mock_prs, tmp_path):
    """Same PR linked to multiple issues appears only once."""
    mock_sprint.return_value = (
        [
            {"key": "PROJ-100", "id": "100001", "summary": "a", "status": "Open"},
            {"key": "PROJ-101", "id": "100002", "summary": "b", "status": "Open"},
        ],
        "Sprint 1",
    )
    # Both issues return the same PR id
    mock_prs.return_value = [
        {"id": "9999", "name": "Shared PR", "status": "OPEN", "url": "", "author": {"name": "Z"}, "reviewers": []},
    ]

    config = {"JIRA_BASE_URL": "https://x", "JIRA_PROJECT": "PROJ", "JIRA_EMAIL": "u", "JIRA_API_TOKEN": "t"}
    result = _gather_jira(config, workspace_dir=tmp_path)

    assert result["pr_count"] == 1
    assert result["prs"][0]["id"] == "9999"


# ---------------------------------------------------------------------------
# priority + labels propagation
# ---------------------------------------------------------------------------

@patch("scripts.standup.gather_pr_queue._get_prs_for_issue")
@patch("scripts.standup.gather_pr_queue._get_sprint_issues_with_ids")
def test_priority_and_labels_propagated_via_jira_api(mock_sprint, mock_prs, tmp_path):
    """priority and labels from Jira issue are included in the PR entry."""
    mock_sprint.return_value = (
        [
            {
                "key": "PROJ-100",
                "id": "100001",
                "summary": "do stuff",
                "status": "In Review",
                "priority": "High",
                "labels": ["2609-release", "backend"],
            }
        ],
        "Sprint 1",
    )
    mock_prs.return_value = [
        {
            "id": "111",
            "name": "PROJ-100: Fix thing",
            "status": "OPEN",
            "url": "https://bitbucket.org/org/repo/pull-requests/111",
            "author": {"name": "Alice"},
            "reviewers": [],
        }
    ]
    config = {
        "JIRA_BASE_URL": "https://jira.example.com",
        "JIRA_PROJECT": "PROJ",
        "JIRA_EMAIL": "u",
        "JIRA_API_TOKEN": "t",
    }
    result = _gather_jira(config, workspace_dir=tmp_path)

    assert result["pr_count"] == 1
    pr = result["prs"][0]
    assert pr["priority"] == "High"
    assert "2609-release" in pr["labels"]
    assert "backend" in pr["labels"]


@patch("scripts.standup.gather_pr_queue._get_prs_for_issue")
def test_priority_and_labels_from_signals_json(mock_prs, tmp_path):
    """priority and labels from signals.json fast-path are included in the PR entry."""
    signals = {
        "sprint": {"name": "Sprint 7"},
        "issues": [
            {
                "key": "PROJ-200",
                "id": "200001",
                "summary": "Important fix",
                "status": "In Review",
                "priority": "Critical",
                "labels": ["2609-release"],
            }
        ],
    }
    (tmp_path / "signals.json").write_text(json.dumps(signals))

    mock_prs.return_value = [
        {
            "id": "222",
            "name": "PROJ-200: critical fix",
            "status": "OPEN",
            "url": "https://bitbucket.org/org/repo/pull-requests/222",
            "author": {"name": "Bob"},
            "reviewers": [],
        }
    ]
    config = {
        "JIRA_BASE_URL": "https://jira.example.com",
        "JIRA_PROJECT": "PROJ",
        "JIRA_EMAIL": "u",
        "JIRA_API_TOKEN": "t",
    }
    result = _gather_jira(config, workspace_dir=tmp_path)

    assert result["pr_count"] == 1
    pr = result["prs"][0]
    assert pr["priority"] == "Critical"
    assert "2609-release" in pr["labels"]


# ---------------------------------------------------------------------------
# _compute_gh_ci_status
# ---------------------------------------------------------------------------

class TestComputeGhCiStatus:
    def test_empty_rollup(self):
        assert _compute_gh_ci_status([]) == "unknown"

    def test_none_rollup(self):
        assert _compute_gh_ci_status(None) == "unknown"  # type: ignore[arg-type]

    def test_all_success(self):
        rollup = [
            {"__typename": "CheckRun", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"__typename": "StatusContext", "state": "SUCCESS"},
        ]
        assert _compute_gh_ci_status(rollup) == "pass"

    def test_any_failure_conclusion(self):
        rollup = [
            {"__typename": "CheckRun", "conclusion": "SUCCESS", "status": "COMPLETED"},
            {"__typename": "CheckRun", "conclusion": "FAILURE", "status": "COMPLETED"},
        ]
        assert _compute_gh_ci_status(rollup) == "fail"

    def test_status_context_error(self):
        rollup = [{"__typename": "StatusContext", "state": "ERROR"}]
        assert _compute_gh_ci_status(rollup) == "fail"

    def test_action_required(self):
        rollup = [{"__typename": "CheckRun", "conclusion": "ACTION_REQUIRED", "status": "COMPLETED"}]
        assert _compute_gh_ci_status(rollup) == "fail"

    def test_pending_no_failure(self):
        rollup = [
            {"__typename": "CheckRun", "conclusion": None, "status": "IN_PROGRESS"},
            {"__typename": "CheckRun", "conclusion": "SUCCESS", "status": "COMPLETED"},
        ]
        assert _compute_gh_ci_status(rollup) == "pending"

    def test_failure_overrides_pending(self):
        rollup = [
            {"__typename": "CheckRun", "conclusion": None, "status": "IN_PROGRESS"},
            {"__typename": "CheckRun", "conclusion": "FAILURE", "status": "COMPLETED"},
        ]
        assert _compute_gh_ci_status(rollup) == "fail"

    def test_queued_is_pending(self):
        rollup = [{"__typename": "CheckRun", "conclusion": None, "status": "QUEUED"}]
        assert _compute_gh_ci_status(rollup) == "pending"

    def test_neutral_counts_as_success(self):
        rollup = [{"__typename": "CheckRun", "conclusion": "NEUTRAL", "status": "COMPLETED"}]
        assert _compute_gh_ci_status(rollup) == "pass"


# ---------------------------------------------------------------------------
# _enrich_prs_with_metrics — verify enrichment adds classification fields
# ---------------------------------------------------------------------------

from unittest.mock import patch as _patch


class TestEnrichPrsWithMetrics:
    def test_bb_enrichment_adds_fields(self):
        from scripts.standup.gather_pr_queue import _enrich_prs_with_metrics

        prs = [{
            "id": "42", "title": "feat: add billing", "author": "alice",
            "labels": [], "branch": "feature/billing",
        }]
        fake_files = [{"path": "src/billing/charge.go", "additions": 50, "deletions": 10}]
        with _patch("scripts.mq._shared.fetch_pr_files", return_value=fake_files):
            _enrich_prs_with_metrics(prs, {"BITBUCKET_WORKSPACE": "acme"}, "jira")

        pr = prs[0]
        assert "pr_type" in pr
        assert "category" in pr
        assert "risk_tier" in pr
        assert "blast_radius" in pr
        assert "complexity" in pr
        assert "is_hotspot" in pr
        assert pr["total_loc"] == 60

    def test_gh_enrichment_adds_fields(self):
        from scripts.standup.gather_pr_queue import _enrich_prs_with_metrics

        prs = [{
            "id": "99", "title": "fix: auth crash", "author": "bob",
            "labels": [{"name": "bug"}], "headRefName": "fix/auth-npe",
        }]
        fake_files = [{"path": "src/auth/handler.go", "additions": 20, "deletions": 5}]
        with _patch("scripts.common.gh_api.fetch_pr_files", return_value=fake_files):
            _enrich_prs_with_metrics(prs, {"GH_ORG": "acme", "GH_REPO": "app"}, "github")

        pr = prs[0]
        assert pr["pr_type"] == "bug"
        assert pr["is_hotspot"] is True
        assert pr["total_loc"] == 25

    def test_empty_prs_no_error(self):
        from scripts.standup.gather_pr_queue import _enrich_prs_with_metrics
        _enrich_prs_with_metrics([], {}, "jira")

    def test_file_fetch_error_still_enriches_from_title(self):
        """When diffstat fetch raises, PR still gets title-based classification."""
        from scripts.standup.gather_pr_queue import _enrich_prs_with_metrics

        prs = [{
            "id": "77", "title": "fix: critical auth bug", "author": "alice",
            "labels": [{"name": "bug"}], "branch": "fix/auth",
        }]
        with _patch("scripts.mq._shared.fetch_pr_files", side_effect=RuntimeError("network")):
            _enrich_prs_with_metrics(prs, {"BITBUCKET_WORKSPACE": "acme"}, "jira")

        pr = prs[0]
        assert pr["pr_type"] == "bug"
        assert pr["total_loc"] == 0
        assert "risk_tier" in pr


def test_main_narrows_the_queue_for_me(tmp_path, monkeypatch):
    from scripts.standup import gather_pr_queue as g
    cfg = {"DEFAULT_TRACKER": "jira", "SLACK_MESSAGE": "--me", "WORKSPACE_DIR": str(tmp_path)}
    result = {"sprint": "S", "pr_count": 2, "prs": [{"author": "Ann Lee", "reviewers": []}, {"author": "Bob", "reviewers": []}]}
    me = {"account_id": "a", "display_name": "Ann Lee", "login": ""}
    monkeypatch.setattr(g, "load_config", lambda required=None: cfg)
    monkeypatch.setattr(g, "get_workspace_dir", lambda c: tmp_path)
    monkeypatch.setattr(g, "_gather_jira", lambda c, w: result)
    monkeypatch.setattr(g, "_enrich_prs_with_metrics", lambda *a, **k: None)
    monkeypatch.setattr(g, "enrich_with_signals", lambda *a, **k: None)
    monkeypatch.setattr("scripts.common.scope.resolve_me", lambda c, t: me)
    g.main()
    out = json.loads((tmp_path / "pr_queue.json").read_text())
    assert out["pr_count"] == 1 and out["scope"] == {"me": "Ann Lee"}


# ---------------------------------------------------------------------------
# _gather_jira — the sprint's PRs, plus the PRs where the requester is a reviewer
# ---------------------------------------------------------------------------

_JIRA_CFG = {"JIRA_BASE_URL": "https://jira.example.com", "JIRA_PROJECT": "PROJ", "JIRA_EMAIL": "u@example.com",
             "JIRA_API_TOKEN": "t", "BITBUCKET_WORKSPACE": "w", "BITBUCKET_REPO": "r"}
_ME = {"account_id": "a1", "display_name": "Ann Lee", "login": ""}


def _bb(pr_id, title, author="ci-bot", reviewers=(), branch="feature/x", age_hours=48):
    return {"id": pr_id, "title": title, "author": author, "reviewers": list(reviewers), "branch": branch,
            "url": f"https://bitbucket.org/w/r/pull-requests/{pr_id}", "age_hours": age_hours}


def _gather(tmp_path, pool, config=None, me=None):
    """Run _gather_jira with a Bitbucket that answers each server-side query from ``pool`` the way Bitbucket would."""
    sprint = ([{"key": "PROJ-1", "id": "1", "summary": "sprint ticket", "status": "In Review"}], "S")
    queries: list[str] = []

    def bitbucket(config, target_branch="", query=""):
        queries.append(query)
        if "reviewers.account_id" in query:
            return [p for p in pool if "Ann Lee" in p["reviewers"]]
        return [p for p in pool if "PROJ-" in p["title"] or "PROJ-" in p["branch"]]    # a substring search: the caller must re-check

    with patch("scripts.standup.gather_pr_queue._get_sprint_issues_with_ids", return_value=sprint), \
         patch("scripts.standup.gather_pr_queue._get_prs_for_issue", return_value=[]), \
         patch("scripts.standup.gather_pr_queue.bb_get_open_prs", side_effect=bitbucket), \
         patch("scripts.common.scope.resolve_me", return_value=me) as resolve:
        result = _gather_jira({**_JIRA_CFG, **(config or {})}, workspace_dir=tmp_path)
    return result, resolve, queries


@pytest.mark.parametrize("message", ["", "prs", "--me", "--reviewing-all", "x--reviewing"])
def test_gather_jira_is_sprint_only_unless_asked_for_review_prs(tmp_path, message):
    """Review PRs are opt-in: a bot lists the whole team as reviewers, so by default only the sprint's PRs are listed."""
    pool = [_bb("10", "PROJ-1: fix"), _bb("20", "PROJ-500: elsewhere", reviewers=["Ann Lee"])]
    result, resolve, queries = _gather(tmp_path, pool, config={"SLACK_USER_TAG": "ann@example.com", "SLACK_MESSAGE": message}, me=_ME)
    assert [p["id"] for p in result["prs"]] == ["10"]
    resolve.assert_not_called()
    assert not any("reviewers.account_id" in q for q in queries)


def test_gather_jira_lists_prs_that_name_a_sprint_ticket_whoever_wrote_them(tmp_path):
    """A bot's PR for a sprint ticket has no dev-status link and its author is not on the sprint: match it by ticket key."""
    pool = [_bb("10", "PROJ-1: bot fix"), _bb("11", "PROJ-999: other sprint"), _bb("12", "chore", branch="bugfix/PROJ-1-thing"),
            _bb("13", "PROJ-10: another ticket")]
    result, _, queries = _gather(tmp_path, pool)
    assert sorted(p["id"] for p in result["prs"]) == ["10", "12"] and result["pr_count"] == 2
    assert {p["jira_key"] for p in result["prs"]} == {"PROJ-1"} and result["prs"][0]["jira_summary"] == "sprint ticket"
    assert result["prs"][0]["author"] == "ci-bot" and result["prs"][0]["age_days"] == 2.0
    assert len(queries) == 1 and 'title ~ "PROJ-1"' in queries[0] and 'source.branch.name ~ "PROJ-1"' in queries[0]   # asked the server, not a 250-PR listing


def test_gather_jira_adds_prs_where_the_requester_is_a_reviewer(tmp_path):
    pool = [_bb("10", "PROJ-1: fix"), _bb("20", "PROJ-500: elsewhere", reviewers=["Ann Lee", "Bob"]), _bb("21", "PROJ-501: elsewhere", reviewers=["Bob"]),
            _bb("22", "PROJ-502: mine to write", author="Ann Lee")]
    result, resolve, queries = _gather(tmp_path, pool, config={"SLACK_USER_TAG": "ann@example.com", "SLACK_MESSAGE": "--reviewing"}, me=_ME)
    assert sorted(p["id"] for p in result["prs"]) == ["10", "20"]       # authored PRs outside the sprint are not added
    review_query = next(q for q in queries if "reviewers.account_id" in q)
    assert review_query.startswith('reviewers.account_id="a1"')          # server-side, by the requester's Atlassian account id
    assert "draft = false" in review_query and "updated_on >" in review_query   # not every PR a bot added the whole team to
    resolve.assert_called_once_with({**_JIRA_CFG, "SLACK_USER_TAG": "ann@example.com", "SLACK_MESSAGE": "--reviewing"}, "jira")


def test_gather_jira_reviewing_without_a_slack_user_adds_nothing_and_does_not_look_anyone_up(tmp_path):
    """A cron run has no requester: the credentials' own account must not turn into 'the' reviewer."""
    pool = [_bb("10", "PROJ-1: fix"), _bb("20", "PROJ-500: elsewhere", reviewers=["Ann Lee"])]
    result, resolve, queries = _gather(tmp_path, pool, config={"SLACK_MESSAGE": "--reviewing"})
    assert [p["id"] for p in result["prs"]] == ["10"]
    resolve.assert_not_called()
    assert not any("reviewers.account_id" in q for q in queries)


def test_gather_jira_unresolvable_requester_adds_nothing(tmp_path):
    pool = [_bb("10", "PROJ-1: fix"), _bb("20", "PROJ-500: elsewhere", reviewers=["Ann Lee"])]
    result, _, _ = _gather(tmp_path, pool, config={"SLACK_USER_TAG": "ann@example.com", "SLACK_MESSAGE": "--reviewing"}, me=None)
    assert [p["id"] for p in result["prs"]] == ["10"]


def test_gather_jira_does_not_list_a_pr_twice(tmp_path):
    sprint = ([{"key": "PROJ-1", "id": "1", "summary": "s", "status": "In Review"}], "S")
    dev = [{"id": "10", "name": "PROJ-1: fix", "status": "OPEN", "url": "u", "author": {"name": "A"}, "reviewers": []}]
    with patch("scripts.standup.gather_pr_queue._get_sprint_issues_with_ids", return_value=sprint), \
         patch("scripts.standup.gather_pr_queue._get_prs_for_issue", return_value=dev), \
         patch("scripts.standup.gather_pr_queue.bb_get_open_prs", return_value=[_bb("10", "PROJ-1: fix")]):
        assert [p["id"] for p in _gather_jira(_JIRA_CFG, workspace_dir=tmp_path)["prs"]] == ["10"]


def test_review_query_is_recent_non_draft_prs_of_the_requester():
    from datetime import date
    from scripts.standup.gather_pr_queue import review_query
    assert review_query("712020:abc", date(2026, 12, 21)) == 'reviewers.account_id="712020:abc" AND draft = false AND updated_on > 2026-12-07'
