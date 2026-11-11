"""scripts/common/team_resolver.py against a fake Jira speaking the real REST shapes (requests-level), plus CODEOWNERS fallbacks."""

import re
from unittest.mock import MagicMock, patch

from scripts.common import jira_api, team_resolver as tr

RULES = [("/billing/", ["@org/payments"]), ("/web/", ["@org/frontend"]), ("/auth/", ["@org/identity"])]
CONFIG = {"JIRA_BASE_URL": "https://j.example", "JIRA_EMAIL": "me@example.com", "JIRA_API_TOKEN": "t"}


def resp(data, status=200):
    r = MagicMock()
    r.status_code, r.ok = status, status < 400
    r.json.return_value = data
    r.text = ""
    return r


class FakeJira:
    """Issues by key, users by query, and the issues assigned to each account."""

    def __init__(self, issues=None, users=None, assigned=None, fail_search=False):
        self.issues, self.users, self.assigned, self.fail_search = issues or {}, users or {}, assigned or {}, fail_search
        self.searches: list[str] = []

    def get(self, url, headers=None, params=None, timeout=None):
        if url.endswith("/rest/api/3/field"):
            return resp([{"id": "customfield_1", "name": "Eng Scrum Team"}, {"id": "customfield_2", "name": "Other"}])
        if url.endswith("/user/search"):
            return resp(self.users.get(params["query"], []))
        raise AssertionError(url)

    def search(self, jql, fields):
        self.searches.append(jql)
        if self.fail_search:
            return resp({}, 500)
        if jql.startswith("key in"):
            keys = re.findall(r"[A-Z][A-Z0-9_]+-\d+", jql)
            return resp({"issues": [{"key": k, "fields": self.issues[k]} for k in keys if k in self.issues]})
        m = re.match(r'assignee = "(.+?)"', jql)
        return resp({"issues": [{"fields": {"customfield_1": t}} for t in self.assigned.get(m.group(1), [])]})

    def request(self, method, url, headers=None, timeout=None, json=None, **kw):
        assert url.endswith("/rest/api/3/search/jql")
        return self.search(json["jql"], json["fields"])

    def post(self, url, headers=None, json=None, timeout=None):
        assert url.endswith("/rest/api/3/search/jql")
        return self.search(json["jql"], json["fields"])

    def __enter__(self):
        jira_api._field_id_cache.clear(); jira_api._user_team_cache.clear(); tr._issue_cache.clear(); tr._author_cache.clear()
        self._p = [patch("scripts.common.jira_api.requests.get", side_effect=self.get), patch("scripts.common.jira_api.requests.request", side_effect=self.request),
                   patch("scripts.common.jira_api.requests.post", side_effect=self.post),
                   patch("scripts.common.http_retry.time.sleep")]
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


def issue(team, typ="Story", prio="High", comps=("api",), summary="s"):
    return {"customfield_1": {"value": team}, "issuetype": {"name": typ}, "priority": {"name": prio}, "components": [{"name": c} for c in comps],
            "summary": summary, "status": {"name": "Done"}}


def pr(num, title="change", author="dev", files=(("billing/a.py", 5, 1),), **kw):
    return {"number": num, "title": title, "author": author, "labels": [], "body": "", "branch": "",
            "file_changes": [{"path": p, "additions": a, "deletions": d} for p, a, d in files], **kw}


class TestJiraTeam:
    def test_team_comes_from_the_linked_issue_even_when_codeowners_disagree(self):
        with FakeJira(issues={"PROJ-1": issue("Core Scrum")}):
            prs = [pr(1, title="PROJ-1: add export")]
            tr.attach(prs, CONFIG, RULES)
        assert prs[0]["team"] == "Core Scrum" and prs[0]["team_source"] == "jira"
        assert prs[0]["code_owners"] == ["payments"]
        assert prs[0]["jira_issue"] == {"key": "PROJ-1", "team": "Core Scrum", "type": "Story", "priority": "High", "components": "api", "summary": "s", "status": "Done"}

    def test_keys_are_found_in_title_branch_then_body_and_a_linked_jira_issue_wins(self):
        assert tr.pr_issue_key({"title": "x PROJ-2", "branch": "PROJ-9-y"}) == "PROJ-2"
        assert tr.pr_issue_key({"title": "x", "branch": "feature/PROJ-9-y"}) == "PROJ-9"
        assert tr.pr_issue_key({"title": "x", "body": "closes PROJ-3"}) == "PROJ-3"
        assert tr.pr_issue_key({"title": "PROJ-2", "linked_issue": {"source": "jira", "key": "PROJ-7"}}) == "PROJ-7"
        assert tr.pr_issue_key({"title": "no key"}) == ""

    def test_issues_are_fetched_in_batches_of_100_and_cached(self):
        issues = {f"PROJ-{i}": issue("T") for i in range(1, 151)}
        with FakeJira(issues=issues) as j:
            prs = [pr(i, title=f"PROJ-{i} x") for i in range(1, 151)]
            tr.attach(prs, CONFIG, authors=False)
            first = len(j.searches)
            tr.attach(prs, CONFIG, authors=False)
            assert first == 2 and len(j.searches) == 2   # 150 keys -> 2 calls; the second attach is served from the cache
        assert {p["team"] for p in prs} == {"T"}

    def test_an_issue_without_a_team_falls_through(self):
        with FakeJira(issues={"PROJ-1": {**issue(""), "customfield_1": None}}):
            prs = [pr(1, title="PROJ-1 x", author="")]
            tr.attach(prs, CONFIG, RULES)
        assert prs[0]["team"] == "payments" and prs[0]["team_source"] == "codeowners" and prs[0]["jira_issue"]["type"] == "Story"


class TestAuthorFallback:
    def test_author_team_is_used_when_the_pr_has_no_jira_key(self):
        with FakeJira(users={"dana dev": [{"accountId": "acc1", "emailAddress": ""}]}, assigned={"acc1": [{"value": "Search Scrum"}]}):
            prs = [pr(1, author="Dana Dev")]
            tr.attach(prs, CONFIG, RULES)
        assert prs[0]["team"] == "Search Scrum" and prs[0]["team_source"] == "author" and prs[0]["code_owners"] == ["payments"]

    def test_each_author_is_looked_up_once(self):
        with FakeJira(users={"dana dev": [{"accountId": "acc1"}]}, assigned={"acc1": [{"value": "Search Scrum"}]}) as j:
            tr.attach([pr(1, author="Dana Dev"), pr(2, author="Dana Dev")], CONFIG, RULES)
            assert sum(s.startswith("assignee") for s in j.searches) == 1

    def test_an_ambiguous_author_is_not_guessed(self):
        with FakeJira(users={"dana": [{"accountId": "a"}, {"accountId": "b"}]}):
            prs = [pr(1, author="Dana")]
            tr.attach(prs, CONFIG, RULES)
        assert prs[0]["team_source"] == "codeowners"

    def test_authors_can_be_switched_off(self):
        with FakeJira(users={"dana dev": [{"accountId": "acc1"}]}, assigned={"acc1": [{"value": "X"}]}) as j:
            tr.attach([pr(1, author="Dana Dev")], CONFIG, RULES, authors=False)
            assert j.searches == []


class TestFallbacks:
    def test_without_jira_credentials_codeowners_label_then_directory(self):
        prs = [pr(1), pr(2, files=(("misc/a.py", 3, 1),), labels=["team/growth"]), pr(3, files=(("misc/b.py", 3, 1),))]
        tr.attach(prs, {}, RULES)
        assert [(p["team"], p["team_source"]) for p in prs] == [("payments", "codeowners"), ("growth", "label"), ("area:misc", "area")]
        assert prs[1]["code_owners"] == [] and "jira_issue" not in prs[0]

    def test_a_jira_outage_degrades_to_code_owners_without_failing(self):
        with FakeJira(issues={"PROJ-1": issue("T")}, fail_search=True):
            prs = [pr(1, title="PROJ-1 x", author="")]
            tr.attach(prs, CONFIG, RULES)
        assert prs[0]["team"] == "payments" and prs[0]["team_source"] == "codeowners"

    def test_a_pr_spanning_many_areas_keeps_the_biggest_owners_and_the_first_is_its_team(self):
        files = (("billing/a.py", 1, 1), ("billing/b.py", 1, 1), ("auth/a.py", 1, 1), ("web/x.ts", 1, 1), ("other/p.proto", 1, 1))
        p = pr(1, files=files)
        tr.attach([p], {}, RULES + [("/other/", ["@org/misc"])])
        assert len(p["code_owners"]) == tr.MAX_TEAMS and p["team"] == "payments"

    def test_keys_are_validated_before_they_reach_jql(self):
        with FakeJira() as j:
            assert tr.issue_facts(CONFIG, ['PROJ-1") OR (project = X', "bad key"]) == {} and j.searches == []


def test_labels_can_be_names_or_objects():
    prs = [pr(1, files=(("misc/a.py", 3, 1),), labels=[{"name": "team/growth"}]), pr(2, files=(("misc/a.py", 3, 1),), labels=["team/search"])]
    tr.attach(prs, {})
    assert [p["team"] for p in prs] == ["growth", "search"]
