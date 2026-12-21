"""``bb_helpers.get_open_prs``: server-side filtering (the repo has far more open PRs than the 5-page listing returns)."""

from unittest.mock import MagicMock, patch

from scripts.standup.bb_helpers import get_open_prs

CFG = {"BITBUCKET_WORKSPACE": "w", "BITBUCKET_REPO": "r", "BITBUCKET_USERNAME": "u", "BITBUCKET_TOKEN": "t"}


def _page(*ids):
    values = [{"id": i, "title": f"T{i}", "author": {"display_name": "A"}, "reviewers": [], "created_on": "2026-12-01T00:00:00Z",
               "source": {"branch": {"name": "b"}}, "destination": {"branch": {"name": "main"}}, "links": {"html": {"href": f"u/{i}"}}} for i in ids]
    return MagicMock(ok=True, json=lambda: {"values": values})


def _query_sent(**kwargs):
    with patch("scripts.standup.bb_helpers.requests.get", return_value=_page(1)) as get:
        get_open_prs(CFG, **kwargs)
    return get.call_args.kwargs["params"]


def test_no_query_sends_no_q():
    assert "q" not in _query_sent()


def test_query_is_sent_as_q():
    assert _query_sent(query='reviewers.account_id="712020:abc"')["q"] == 'reviewers.account_id="712020:abc"'


def test_query_and_target_branch_are_both_applied():
    q = _query_sent(query='title ~ "K-1"', target_branch="main")["q"]
    assert q == '(title ~ "K-1") AND destination.branch.name="main"'


def test_returns_the_prs_of_the_page():
    with patch("scripts.standup.bb_helpers.requests.get", return_value=_page(7, 8)):
        assert [p["id"] for p in get_open_prs(CFG, query="x")] == [7, 8]
