"""Tests for scripts/common/scope.py: the ``--me`` flag and narrowing standup signals to one person."""

from unittest.mock import patch

import pytest

from scripts.common import scope

ME = {"account_id": "a1", "display_name": "Ann Lee", "login": ""}


def signals():
    return {
        "tracker": "jira", "team_members": ["Ann Lee", "Bob Ray"],
        "issues": [
            {"key": "A-1", "assignee": "Ann Lee", "assignee_account_id": "a1", "lane": "in_progress"},
            {"key": "A-2", "assignee": "Bob Ray", "assignee_account_id": "b1", "lane": "pending"},
            {"key": "A-3", "assignee": "unassigned", "assignee_account_id": "", "lane": "pending"},
        ],
        "open_prs": [
            {"id": 1, "author": "Ann Lee", "reviewers": ["Bob Ray"]},
            {"id": 2, "author": "Bob Ray", "reviewers": ["Ann Lee"]},
            {"id": 3, "author": "Bob Ray", "reviewers": ["Cy"]},
        ],
    }


class TestWantsMe:
    def test_flag_anywhere_as_a_whole_token(self):
        assert scope.wants_me("standup --me") and scope.wants_me("--me --full")

    def test_not_a_substring(self):
        assert not scope.wants_me("--merge --mentor") and not scope.wants_me("") and not scope.wants_me(None)


class TestNarrow:
    def test_keeps_my_issues_and_prs_i_wrote_or_review(self):
        out = scope.narrow(signals(), ME)
        assert [i["key"] for i in out["issues"]] == ["A-1"]
        assert [p["id"] for p in out["open_prs"]] == [1, 2]
        assert out["team_members"] == ["Ann Lee"]
        assert out["scope"] == {"me": "Ann Lee"}

    def test_github_login_matches_assignee_and_author(self):
        s = {"tracker": "github", "issues": [{"key": "#1", "assignee": "ann"}, {"key": "#2", "assignee": "bob"}],
             "open_prs": [{"id": 5, "author": "ann", "reviewers": []}, {"id": 6, "author": "bob", "reviewers": ["cy"]}]}
        out = scope.narrow(s, {"account_id": "", "display_name": "", "login": "ann"})
        assert [i["key"] for i in out["issues"]] == ["#1"] and [p["id"] for p in out["open_prs"]] == [5]

    def test_finished_issues_are_narrowed_too(self):
        s = signals() | {"done_issues": [{"key": "A-9", "assignee": "Ann Lee", "assignee_account_id": "a1"}, {"key": "A-8", "assignee": "Bob Ray", "assignee_account_id": "b1"}]}
        assert [i["key"] for i in scope.narrow(s, ME)["done_issues"]] == ["A-9"]

    def test_does_not_mutate_the_input(self):
        s = signals()
        scope.narrow(s, ME)
        assert len(s["issues"]) == 3


class TestResolveMe:
    def test_slack_email_resolves_through_jira(self):
        cfg = {"SLACK_USER_TAG": "ann@example.com"}
        with patch("scripts.common.scope.jira_api.resolve_user", return_value={"account_id": "a1", "display_name": "Ann Lee"}) as r:
            assert scope.resolve_me(cfg, "jira") == ME
        r.assert_called_once_with(cfg, "ann@example.com")

    def test_without_a_slack_user_it_is_the_credentials_account(self):
        with patch("scripts.common.scope.jira_api.current_user", return_value={"account_id": "a1", "display_name": "Ann Lee"}):
            assert scope.resolve_me({}, "jira") == ME

    def test_slack_name_that_is_not_an_email_is_unresolvable_not_a_guess(self):
        assert scope.resolve_me({"SLACK_USER_TAG": "ann"}, "jira") is None

    def test_unknown_email_is_none(self):
        with patch("scripts.common.scope.jira_api.resolve_user", return_value=None):
            assert scope.resolve_me({"SLACK_USER_TAG": "x@example.com"}, "jira") is None

    def test_github_uses_the_token_account(self):
        with patch("scripts.common.scope._github_login", return_value="ann"):
            assert scope.resolve_me({}, "github") == {"account_id": "", "display_name": "", "login": "ann"}


class TestApply:
    def test_without_the_flag_nothing_changes(self):
        s = signals()
        assert scope.apply({"SLACK_MESSAGE": "standup"}, s) is s

    def test_unresolvable_me_keeps_the_team_and_says_so(self):
        with patch("scripts.common.scope.resolve_me", return_value=None):
            out = scope.apply({"SLACK_MESSAGE": "--me"}, signals())
        assert len(out["issues"]) == 3
        assert "--me" in out["scope_note"] and "whole team" in out["scope_note"]

    def test_resolved_me_narrows(self):
        with patch("scripts.common.scope.resolve_me", return_value=ME):
            out = scope.apply({"SLACK_MESSAGE": "--me"}, signals())
        assert [i["key"] for i in out["issues"]] == ["A-1"]


class TestDescribe:
    def test_team_view_says_nothing(self):
        assert scope.describe(signals()) == ""

    def test_me_view_names_the_person(self):
        assert scope.describe({"scope": {"me": "Ann Lee"}}) == "Scope: Ann Lee only (--me)"

    def test_unresolved_me_shows_the_note(self):
        assert scope.describe({"scope_note": "--me could not be resolved to your account, so this is the whole team."}) == "--me could not be resolved to your account, so this is the whole team."


class TestNarrowInsights:
    def test_events_are_narrowed_to_the_person(self):
        s = signals() | {"insights": {"events": [{"kind": "merged", "who": "Ann Lee"}, {"kind": "merged", "who": "Bob Ray"}], "available": ["merged"]}}
        out = scope.narrow(s, ME)
        assert out["insights"]["events"] == [{"kind": "merged", "who": "Ann Lee"}] and out["insights"]["available"] == ["merged"]


class TestQueue:
    """The PR queue (``prs``) has no issues: only the PRs the requester wrote or was asked to review."""

    def result(self):
        return {"sprint": "S1", "pr_count": 3, "prs": [
            {"pr_number": 1, "author": "Ann Lee", "reviewers": []},
            {"pr_number": 2, "author": "Bob Ray", "reviewers": ["Ann Lee"]},
            {"pr_number": 3, "author": "Bob Ray", "reviewers": ["Cy"]}]}

    def test_narrow_queue_keeps_my_prs_and_recounts(self):
        out = scope.narrow_queue(self.result(), ME)
        assert [p["pr_number"] for p in out["prs"]] == [1, 2] and out["pr_count"] == 2 and out["scope"] == {"me": "Ann Lee"}
        assert "issues" not in out and "open_prs" not in out

    def test_apply_queue_without_the_flag_is_untouched(self):
        r = self.result()
        assert scope.apply_queue({"SLACK_MESSAGE": "prs"}, "jira", r) is r

    def test_apply_queue_with_me(self):
        with patch("scripts.common.scope.resolve_me", return_value=ME) as res:
            out = scope.apply_queue({"SLACK_MESSAGE": "--me"}, "jira", self.result())
        res.assert_called_once_with({"SLACK_MESSAGE": "--me"}, "jira")
        assert out["pr_count"] == 2

    def test_apply_queue_unresolvable_keeps_everything_and_notes(self):
        with patch("scripts.common.scope.resolve_me", return_value=None):
            out = scope.apply_queue({"SLACK_MESSAGE": "--me"}, "jira", self.result())
        assert out["pr_count"] == 3 and "whole team" in scope.describe(out)


@pytest.mark.parametrize("message", ["", "prs", "standup --merge", "--meeting", None, "show --me-too"])
def test_nothing_is_narrowed_without_the_me_flag_even_with_a_slack_user(message):
    """--me is never the default: a known Slack user alone must not narrow a report (and must not trigger a lookup)."""
    config = {"SLACK_USER_TAG": "someone@example.com", "SLACK_MESSAGE": message}
    queue, signals = {"prs": [{"author": "A"}], "pr_count": 1}, {"tracker": "jira", "issues": [1], "open_prs": [1]}
    with patch("scripts.common.scope.resolve_me", side_effect=AssertionError("must not look the user up")):
        assert scope.apply_queue(config, "jira", queue) is queue
        assert scope.apply(config, signals) is signals


@pytest.mark.parametrize("text,flag,expected", [
    ("prs --reviewing", "--reviewing", True), ("--reviewing", "--reviewing", True), ("prs", "--reviewing", False),
    ("--reviewing-all", "--reviewing", False), ("x--reviewing", "--reviewing", False), (None, "--reviewing", False), ("", "--me", False),
])
def test_has_flag_is_a_whole_token_match(text, flag, expected):
    assert scope.has_flag(text, flag) is expected
