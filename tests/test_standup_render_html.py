"""Tests for scripts/standup/render_html.py"""

import json
import pytest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch


def _make_signals(sprints=None, issues=None):
    today = date.today()
    end = (today + timedelta(days=3)).isoformat() + "T00:00:00Z"
    return {
        "gathered_at": today.isoformat(),
        "tracker": "jira",
        "current_user": {"displayName": "Test User"},
        "sprint": {"id": 1, "name": "Sprint 1", "board": "Board A", "end_date": end},
        "all_sprints": sprints or [
            {"id": 1, "name": "Sprint 1", "board": "Board A", "end_date": end},
        ],
        "issues": issues or [],
        "open_prs": [],
        "slack_messages": [],
        "config_summary": {"jira_project": "PROJ", "lookback_hours": 26},
    }


def _run(tmp_workspace, monkeypatch, signals, risk_md=""):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    (tmp_workspace / "signals.json").write_text(json.dumps(signals))
    if risk_md:
        (tmp_workspace / "risk_report.md").write_text(risk_md)

    import importlib
    import scripts.standup.render_html as mod
    importlib.reload(mod)

    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 0
    return (tmp_workspace / "reports" / "report.html").read_text()


def test_render_creates_html(tmp_workspace, monkeypatch):
    html = _run(tmp_workspace, monkeypatch, _make_signals())
    assert "<!doctype html" in html.lower()
    assert "Standup Report" in html


def test_render_shows_board_name(tmp_workspace, monkeypatch):
    html = _run(tmp_workspace, monkeypatch, _make_signals())
    assert "Board A" in html
    assert "Sprint 1" in html


def test_render_sprint_on_two_boards_shows_both_boards(tmp_workspace, monkeypatch):
    today = date.today()
    end = (today + timedelta(days=3)).isoformat() + "T00:00:00Z"
    signals = _make_signals(sprints=[
        {"id": 42, "name": "Chupacabra 378", "board": "Scope", "end_date": end},
        {"id": 42, "name": "Chupacabra 378", "board": "AWS & Content", "end_date": end},
    ])
    html = _run(tmp_workspace, monkeypatch, signals)
    assert "Scope" in html
    assert "AWS &amp; Content" in html


def test_render_person_rows_via_brief(tmp_workspace, monkeypatch):
    """Per-person status comes from the brief narrative, not a separate table."""
    brief = "*Alice* — working on PROJ-1\n*Bob* — working on PROJ-2\n"
    html = _run_with_brief(tmp_workspace, monkeypatch, _make_signals(), brief_md=brief)
    assert "Alice" in html
    assert "Bob" in html


def test_render_stale_via_brief(tmp_workspace, monkeypatch):
    """Stale indicators surface through the synthesized brief."""
    brief = "*Carol* — PROJ-9 stale (no update in 3 days)\n"
    html = _run_with_brief(tmp_workspace, monkeypatch, _make_signals(), brief_md=brief)
    assert "stale" in html


def test_render_includes_risk_report(tmp_workspace, monkeypatch):
    risk_md = "## Risks\n\n- 🔴 HIGH: something bad\n- 🟡 MED: medium thing\n"
    html = _run(tmp_workspace, monkeypatch, _make_signals(), risk_md=risk_md)
    assert "something bad" in html
    assert "medium thing" in html
    assert "Risk Report" in html


def test_render_no_risk_section_when_absent(tmp_workspace, monkeypatch):
    """No risk_report.md → Risk Report heading and placeholder must not appear."""
    html = _run(tmp_workspace, monkeypatch, _make_signals())
    assert "Risk Report" not in html
    assert "No risk report generated" not in html


def test_render_missing_signals_exits_1(tmp_workspace, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    import importlib
    import scripts.standup.render_html as mod
    importlib.reload(mod)
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 1


def _run_with_brief(tmp_workspace, monkeypatch, signals, brief_md="", risk_md=""):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    (tmp_workspace / "signals.json").write_text(json.dumps(signals))
    if brief_md:
        (tmp_workspace / "standup_brief.md").write_text(brief_md)
    if risk_md:
        (tmp_workspace / "risk_report.md").write_text(risk_md)

    import importlib
    import scripts.standup.render_html as mod
    importlib.reload(mod)

    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 0
    return (tmp_workspace / "reports" / "report.html").read_text()


def test_brief_included_in_html(tmp_workspace, monkeypatch):
    brief = "## Call to Action\n\nAll 8 PRs have zero reviewers.\n\n## Discussion Questions\n\n1. Who reviews PR #123 today?\n"
    html = _run_with_brief(tmp_workspace, monkeypatch, _make_signals(), brief_md=brief)
    assert "Call to Action" in html
    assert "zero reviewers" in html
    assert "Discussion Questions" in html
    assert "Who reviews PR #123 today?" in html
    assert "brief-section" in html


def test_brief_absent_renders_without_section(tmp_workspace, monkeypatch):
    html = _run_with_brief(tmp_workspace, monkeypatch, _make_signals())
    assert '<div class="brief-section">' not in html


def test_emoji_codes_converted(tmp_workspace, monkeypatch):
    brief = ":rotating_light: Urgent!\n:bust_in_silhouette: Per-person\n:question: Discussion\n"
    html = _run_with_brief(tmp_workspace, monkeypatch, _make_signals(), brief_md=brief)
    assert "🚨" in html
    assert "👤" in html
    assert "❓" in html


def test_brief_slack_bold_rendered(tmp_workspace, monkeypatch):
    """Slack *bold* (single asterisk) should become <strong>."""
    brief = "*Alice* — working on PROJ-1\n"
    html = _run_with_brief(tmp_workspace, monkeypatch, _make_signals(), brief_md=brief)
    assert "<strong>Alice</strong>" in html


def test_mrkdwn_links_rendered_as_anchors(tmp_workspace, monkeypatch):
    """Slack <url|text> links in standup_brief.md should become clickable <a> tags."""
    brief = "🔴 <https://jira.com/browse/PROJ-123|PROJ-123> blocked\n"
    html = _run_with_brief(tmp_workspace, monkeypatch, _make_signals(), brief_md=brief)
    assert '<a href="https://jira.com/browse/PROJ-123">PROJ-123</a>' in html
    assert "&lt;https://jira.com" not in html


_ISSUES = [
    {"key": "PROJ-1", "summary": "Add <thing>", "lane": "in_progress", "status": "In Progress", "assignee": "Ann",
     "url": "https://j.test/PROJ-1", "is_blocked": True, "is_stale": False, "story_points": 3, "points_known": True},
    {"key": "PROJ-2", "summary": "Fix it", "lane": "pending", "status": "To Do", "assignee": "Bob",
     "url": "https://j.test/PROJ-2", "is_blocked": False, "is_stale": True, "story_points": 2, "points_known": True},
]
_PRS = [{"id": 7, "title": "PROJ-1 add thing", "branch": "feature/x", "author": "Bo", "age_hours": 60,
         "reviewers": ["Cy"], "url": "https://bb.test/7"}]


def _dash(tmp_workspace, monkeypatch):
    signals = _make_signals(issues=_ISSUES)
    signals["open_prs"] = _PRS
    return _run(tmp_workspace, monkeypatch, signals)


def test_headline_tiles_count_open_blocked_silent_and_waiting_prs(tmp_workspace, monkeypatch):
    html = _dash(tmp_workspace, monkeypatch)
    for value, label in [("2", "Open tickets"), ("1", "Blocked"), ("1", "Silent"), ("1", "Open PRs"), ("1", "PRs waiting over 2d")]:
        assert f"<b>{value}</b><span>{label}</span>" in html


def test_stage_tracker_shows_each_ticket_with_its_stage_and_escapes_titles(tmp_workspace, monkeypatch):
    html = _dash(tmp_workspace, monkeypatch)
    assert '<a href="https://j.test/PROJ-1">PROJ-1</a>' in html
    assert "Add &lt;thing&gt;" in html
    assert "stage-blocked" in html      # PROJ-1 is blocked at "PR open" (linked PR 7)
    assert "<th class='num'>PR open</th>" in html


def test_needs_review_lists_prs_with_age_author_and_waiting_reviewers(tmp_workspace, monkeypatch):
    html = _dash(tmp_workspace, monkeypatch)
    assert 'href="https://bb.test/7"' in html and 'title="PROJ-1 add thing"' in html
    assert "2d 12h" in html and "Bo" in html and "Cy" in html


def test_no_prs_means_no_needs_review_card_rows(tmp_workspace, monkeypatch):
    html = _run(tmp_workspace, monkeypatch, _make_signals(issues=_ISSUES))
    assert "Needs review" in html and "No data." in html


def test_me_scope_is_named_in_the_report(tmp_workspace, monkeypatch):
    signals = _make_signals(issues=_ISSUES)
    signals["scope"] = {"me": "Ann Lee"}
    assert "Scope: Ann Lee only (--me)" in _run(tmp_workspace, monkeypatch, signals)


def test_unresolved_me_note_is_shown(tmp_workspace, monkeypatch):
    signals = _make_signals()
    signals["scope_note"] = "--me could not be resolved to your account, so this is the whole team."
    assert "so this is the whole team" in _run(tmp_workspace, monkeypatch, signals)


def _monday():
    from scripts.common.progress import insights
    return insights.week_start(date.today())


def _event(kind, who="Ann", when=None):
    when = when or f"{_monday().isoformat()}T09:00:00+00:00"
    return {"kind": kind, "who": who, "when": when, "ref": "#7", "url": "https://bb.test/7", "title": "Fix it"}


def _with(signals, **kw):
    return {**signals, **kw}


def test_deadlines_card_lists_dated_open_tickets_with_orgs_label_pills(tmp_workspace, monkeypatch):
    monkeypatch.setenv("DEADLINE_LABELS", "Vulnerability:vuln")
    due = (date.today() + timedelta(days=30)).isoformat()
    issues = [{**_ISSUES[0], "due_date": due, "labels": ["Vulnerability"]}, {**_ISSUES[1]}]
    html = _run(tmp_workspace, monkeypatch, _with(_make_signals(issues=issues)))
    assert "Deadlines" in html and "30d left" in html and "pill pill-vuln" in html and "PROJ-1" in html


def test_insights_card_counts_this_weeks_events_for_the_team_only(tmp_workspace, monkeypatch):
    signals = _with(_make_signals(issues=_ISSUES), team_members=["Ann"],
                    insights={"events": [_event("merged", "Ann"), _event("merged", "Bob")], "available": ["merged"], "truncated": False})
    html = _run(tmp_workspace, monkeypatch, signals)
    assert "Insights" in html and "PRs merged" in html
    row = html[html.index("PRs merged"):].split("</tr>")[0]
    assert "<td class='heat heat-1'>1</td>" in row            # Ann's merge on Monday, not Bob's
    assert "Approvals given" in html and "heat " in html      # unavailable metric shows dashes


def test_truncated_insights_say_so(tmp_workspace, monkeypatch):
    signals = _with(_make_signals(), insights={"events": [], "available": ["merged"], "truncated": True})
    assert "Partial: only the most recently updated" in _run(tmp_workspace, monkeypatch, signals)


def test_no_insights_card_when_the_fetch_is_switched_off(tmp_workspace, monkeypatch):
    assert "Insights" not in _run(tmp_workspace, monkeypatch, _make_signals())


def test_activity_card_merges_pr_events_and_ticket_comments_newest_first(tmp_workspace, monkeypatch):
    now = datetime.now(timezone.utc)
    issues = [{**_ISSUES[0], "recent_comments": [{"author": "Cy", "text": "looks good", "created": (now - timedelta(minutes=30)).isoformat()}]}]
    signals = _with(_make_signals(issues=issues), insights={"events": [_event("merged", "Ann", (now - timedelta(hours=2)).isoformat())], "available": ["merged"]})
    html = _run(tmp_workspace, monkeypatch, signals)
    assert "Activity" in html
    assert html.index("commented on PROJ-1: looks good") < html.index("merged #7 Fix it")
