"""Team resolution and risk levels on REAL Bitbucket PRs and real Jira (read-only).

Run with the credentials in the environment:  PYTHONPATH=. pytest tests/test_pr_audit_teams_risk_integration.py -m integration -v -s

  * the Jira Eng Scrum Team is found for PRs that link an issue, in batches (not one call per PR)
  * "high" risk is a minority, each level has reasons
  * the whole changelog renders from the real data
"""

from __future__ import annotations

import math
from collections import Counter

import pytest

from scripts.analyze import change_impact, changelog_report, pr_fetcher
from scripts.common import jira_api, team_resolver
from scripts.common.config import load_config

pytestmark = pytest.mark.integration
SAMPLE = 40


@pytest.fixture(scope="module")
def prs():
    c = load_config()
    if not all([c.get("JIRA_BASE_URL"), c.get("JIRA_EMAIL"), c.get("JIRA_API_TOKEN")]) or not (c.get("BITBUCKET_WORKSPACE") and c.get("BITBUCKET_REPO") and c.get("BITBUCKET_TOKEN")):
        pytest.skip("Jira and Bitbucket credentials not configured")
    c["DEFAULT_TRACKER"] = "jira"
    jira_api._user_team_cache.clear()
    team_resolver._issue_cache.clear()
    team_resolver._author_cache.clear()
    return c, pr_fetcher.fetch_prs(c, SAMPLE)


def test_teams_come_from_jira_in_batches(prs):
    config, rows = prs
    calls = []
    real = jira_api.search_issues_all
    jira_api.search_issues_all = lambda cfg, jql, fields, limit=500: (calls.append(jql) or real(cfg, jql, fields, limit))
    try:
        team_resolver.attach(rows, config)
    finally:
        jira_api.search_issues_all = real
    sources = Counter(p["team_source"] for p in rows)
    print(f"\n[teams] {len(rows)} PRs, source per PR: {dict(sources)}; teams: {sorted({p['team'] for p in rows if p['team']})}")
    assert sources["jira"] >= 1, f"no PR got its team from Jira: {dict(sources)}"
    assert all(p["team"] for p in rows), "every PR must end up with some team"
    assert sum(q.startswith("key in") for q in calls) <= math.ceil(len(rows) / 100)   # one batched call, not one per PR
    jira_teams = {p["team"] for p in rows if p["team_source"] == "jira"}
    assert not any(t.startswith("area:") for t in jira_teams)


def test_risk_is_a_minority_with_reasons_and_the_changelog_renders(prs):
    config, rows = prs
    facts = change_impact.build_facts(rows, [], config, diff_limit=5, repo_dir="")
    levels = Counter(r["blast"]["level"] for r in facts["prs"])
    print(f"\n[risk] {dict(levels)} of {len(rows)}")
    assert levels["high"] / len(rows) <= 0.35, f"too many PRs rated high: {dict(levels)}"
    assert all(r["blast"]["reasons"] for r in facts["prs"] if r["blast"]["level"] != "low")
    out = changelog_report.merge(facts, None)
    md = changelog_report.render_markdown(out)
    assert "### High-risk changes" in md and "### Team delivery metrics" in md and "Other notable changes" not in md
    assert all(r["url"] for r in out["risk"])
