"""Tests for scripts/common/progress/events.py: dated work events (merged, approved, reviewed, authored, bugs filed).

Fixtures mirror the real response shapes (Bitbucket pull-request activity: ``update`` / ``approval`` / ``comment``;
``gh pr list --json ...,reviews``; Jira search results).
"""

from datetime import date
from unittest.mock import patch

from scripts.common.progress import events

SINCE = date(2026, 12, 7)
PR = {"id": 7, "title": "Fix it", "state": "MERGED", "author": {"display_name": "Ann"}, "created_on": "2026-12-15T09:00:00+00:00",
      "links": {"html": {"href": "https://bb.test/7"}}}
ACTIVITY = [
    {"update": {"state": "OPEN", "date": "2026-12-15T09:00:00+00:00"}},
    {"comment": {"created_on": "2026-12-15T10:00:00+00:00", "deleted": False, "user": {"display_name": "Bob"}}},
    {"comment": {"created_on": "2026-12-15T10:30:00+00:00", "deleted": False, "user": {"display_name": "Bob"}}},
    {"comment": {"created_on": "2026-12-15T10:40:00+00:00", "deleted": True, "user": {"display_name": "Cy"}}},
    {"comment": {"created_on": "2026-12-15T11:00:00+00:00", "deleted": False, "user": {"display_name": "Ann"}}},
    {"approval": {"date": "2026-12-16T08:00:00+00:00", "user": {"display_name": "Bob"}}},
    {"update": {"state": "MERGED", "date": "2026-12-16T09:00:00+00:00"}},
]


def kinds(evs):
    return sorted((e["kind"], e["who"]) for e in evs)


class TestBitbucketPrEvents:
    def test_authored_merged_approved_and_one_review_per_person(self):
        assert kinds(events.bitbucket_pr_events(PR, ACTIVITY, SINCE)) == [
            ("approved", "Bob"), ("authored", "Ann"), ("merged", "Ann"), ("reviewed", "Bob")]

    def test_deleted_comments_and_the_authors_own_comments_are_not_reviews(self):
        who = [e["who"] for e in events.bitbucket_pr_events(PR, ACTIVITY, SINCE) if e["kind"] == "reviewed"]
        assert who == ["Bob"]

    def test_review_time_is_the_first_interaction(self):
        review = next(e for e in events.bitbucket_pr_events(PR, ACTIVITY, SINCE) if e["kind"] == "reviewed")
        assert review["when"] == "2026-12-15T10:00:00+00:00"

    def test_events_before_the_window_are_dropped(self):
        assert events.bitbucket_pr_events(PR, ACTIVITY, date(2026, 12, 16)) != []
        assert [e["kind"] for e in events.bitbucket_pr_events(PR, ACTIVITY, date(2026, 12, 17))] == []

    def test_open_pr_has_no_merged_event(self):
        assert "merged" not in [e["kind"] for e in events.bitbucket_pr_events({**PR, "state": "OPEN"}, ACTIVITY[:-1], SINCE)]

    def test_events_link_to_the_pr(self):
        e = events.bitbucket_pr_events(PR, ACTIVITY, SINCE)[0]
        assert (e["ref"], e["url"], e["title"]) == ("#7", "https://bb.test/7", "Fix it")


GH_PR = {"number": 9, "title": "Add", "url": "https://gh.test/9", "author": {"login": "ann"}, "createdAt": "2026-12-15T09:00:00Z",
         "mergedAt": "2026-12-16T09:00:00Z",
         "reviews": [{"author": {"login": "bob"}, "state": "COMMENTED", "submittedAt": "2026-12-15T10:00:00Z"},
                     {"author": {"login": "bob"}, "state": "APPROVED", "submittedAt": "2026-12-16T08:00:00Z"},
                     {"author": {"login": "ann"}, "state": "COMMENTED", "submittedAt": "2026-12-15T11:00:00Z"}]}


class TestGithubPrEvents:
    def test_authored_merged_approved_reviewed(self):
        assert kinds(events.github_pr_events(GH_PR, SINCE)) == [("approved", "bob"), ("authored", "ann"), ("merged", "ann"), ("reviewed", "bob")]

    def test_unmerged_pr_has_null_merged_at(self):
        assert "merged" not in [e["kind"] for e in events.github_pr_events({**GH_PR, "mergedAt": None}, SINCE)]


class TestJiraBugEvents:
    ISSUES = [{"key": "A-1", "fields": {"summary": "Crash", "created": "2026-12-15T09:00:00.000+0000", "reporter": {"displayName": "Ann"}}}]

    def test_one_event_per_filed_bug(self):
        with patch("scripts.common.progress.events.jira_api.search_issues_all", return_value=self.ISSUES) as s:
            out, truncated = events.jira_bug_events({"JIRA_BASE_URL": "x"}, SINCE)
        assert truncated is False and out == [{"kind": "bugs", "who": "Ann", "when": "2026-12-15T09:00:00.000+0000", "ref": "A-1", "url": "x/browse/A-1", "title": "Crash"}]
        assert "created >= 2026-12-07" in s.call_args.args[1] and "Bug" in s.call_args.args[1]
        assert "project" not in s.call_args.args[1]

    def test_scoped_to_the_configured_project(self):
        with patch("scripts.common.progress.events.jira_api.search_issues_all", return_value=[]) as s:
            events.jira_bug_events({"JIRA_BASE_URL": "x", "JIRA_PROJECT": "PROJ"}, SINCE)
        assert 'project = "PROJ"' in s.call_args.args[1]

    def test_a_result_at_the_cap_is_flagged_truncated(self):
        many = [{"key": f"A-{n}", "fields": {"created": "2026-12-15T09:00:00.000+0000", "reporter": {"displayName": "Ann"}}} for n in range(events.MAX_BUGS)]
        with patch("scripts.common.progress.events.jira_api.search_issues_all", return_value=many):
            evs, truncated = events.jira_bug_events({"JIRA_BASE_URL": "x"}, SINCE)
        assert len(evs) == events.MAX_BUGS and truncated is True


class _Resp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class TestBitbucketEventsRequests:
    CFG = {"BITBUCKET_WORKSPACE": "w", "BITBUCKET_REPO": "r", "BITBUCKET_USERNAME": "u", "BITBUCKET_TOKEN": "t"}

    def _get(self, calls):
        def get(url, auth=None, params=None, timeout=None):
            calls.append((url, params))
            if url.endswith("/pullrequests"):
                return _Resp({"values": [PR]})
            if "page2" in url:
                return _Resp({"values": ACTIVITY[4:]})
            return _Resp({"values": ACTIVITY[:4], "next": "https://bb.test/page2"})
        return get

    def test_activity_pages_are_followed_and_never_larger_than_bitbuckets_maximum(self):
        calls = []
        with patch("scripts.common.progress.events.requests.get", side_effect=self._get(calls)):
            evs, truncated = events.bitbucket_events(self.CFG, SINCE)
        activity_params = [p for u, p in calls if u.endswith("/activity")]
        assert activity_params[0]["pagelen"] <= 50
        assert kinds(evs) == [("approved", "Bob"), ("authored", "Ann"), ("merged", "Ann"), ("reviewed", "Bob")] and truncated is False

    def test_pr_list_is_limited_to_the_window(self):
        calls = []
        with patch("scripts.common.progress.events.requests.get", side_effect=self._get(calls)):
            events.bitbucket_events(self.CFG, SINCE)
        assert "updated_on>=2026-12-07" in calls[0][1]["q"]


class TestCollect:
    def test_failed_source_is_unavailable_not_empty(self):
        with patch("scripts.common.progress.events.bitbucket_events", side_effect=RuntimeError("down")), \
             patch("scripts.common.progress.events.jira_bug_events", return_value=([], False)):
            out = events.collect({}, "jira", SINCE)
        assert out["events"] == [] and out["available"] == ["bugs"]

    def test_both_sources_ok(self):
        with patch("scripts.common.progress.events.bitbucket_events", return_value=([{"kind": "merged"}], False)), \
             patch("scripts.common.progress.events.jira_bug_events", return_value=([{"kind": "bugs"}], False)):
            out = events.collect({}, "jira", SINCE)
        assert sorted(out["available"]) == ["approved", "authored", "bugs", "merged", "reviewed"] and len(out["events"]) == 2

    def test_github_has_no_bug_source(self):
        with patch("scripts.common.progress.events.github_events", return_value=[]):
            assert "bugs" not in events.collect({}, "github", SINCE)["available"]

    def test_truncation_is_reported(self):
        with patch("scripts.common.progress.events.bitbucket_events", return_value=([], True)), \
             patch("scripts.common.progress.events.jira_bug_events", return_value=([], False)):
            assert events.collect({}, "jira", SINCE)["truncated"] is True


class TestGather:
    def test_window_covers_last_week_and_this_week(self):
        from scripts.common.progress import insights
        assert insights.window_start(date(2026, 12, 17)) == date(2026, 12, 7)

    def test_off_switch_skips_every_fetch(self, monkeypatch):
        monkeypatch.setenv("INSIGHTS", "off")
        with patch("scripts.common.progress.events.collect") as c:
            assert events.gather({}, "jira", date(2026, 12, 17)) == {}
        c.assert_not_called()

    def test_on_by_default_and_uses_the_window(self, monkeypatch):
        monkeypatch.delenv("INSIGHTS", raising=False)
        with patch("scripts.common.progress.events.collect", return_value={"events": []}) as c:
            assert events.gather({}, "jira", date(2026, 12, 17)) == {"events": []}
        assert c.call_args.args[2] == date(2026, 12, 7)
