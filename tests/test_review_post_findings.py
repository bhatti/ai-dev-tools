"""Tests for scripts/review/post_findings.py"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from scripts.review.post_findings import _build_slack_text, render_report_md, render_report_html, main


SAMPLE_FINDINGS = {
    "pr_url": "https://github.com/org/repo/pull/42",
    "verdict": "REQUEST_CHANGES",
    "findings": [
        {"severity": "P1", "confidence": "HIGH", "title": "SQL injection risk",
         "file": "db.py", "line": 42, "domain": "security",
         "description": "Raw SQL query", "fix": "Use parameterized queries"},
        {"severity": "P2", "confidence": "MEDIUM", "title": "Missing timeout",
         "file": "client.py", "line": 10, "domain": "sre",
         "description": "HTTP call without timeout", "fix": "Add timeout=30"},
    ],
    "summary": "Two issues found",
}


def test_build_slack_text_contains_verdict():
    text = _build_slack_text(SAMPLE_FINDINGS)
    assert "REQUEST_CHANGES" in text


def test_build_slack_text_severity_order():
    """P1 findings appear before P2 in the text."""
    text = _build_slack_text(SAMPLE_FINDINGS)
    assert 0 <= text.find("🔴 *P1*") < text.find("🟡 *P2*")


def test_build_slack_text_empty_findings():
    data = {"pr_url": "https://github.com/x/y/pull/1", "verdict": "APPROVE",
            "findings": [], "summary": "All good"}
    text = _build_slack_text(data)
    assert "APPROVE" in text
    assert "All good" in text


def test_build_slack_text_includes_pr_url():
    text = _build_slack_text(SAMPLE_FINDINGS)
    assert "https://github.com/org/repo/pull/42" in text


def test_render_report_md_contains_verdict():
    md = render_report_md(SAMPLE_FINDINGS)
    assert "REQUEST_CHANGES" in md
    assert "# " in md  # has a heading


def test_render_report_md_severity_order():
    md = render_report_md(SAMPLE_FINDINGS)
    assert 0 <= md.find("### 🔴 P1") < md.find("### 🟡 P2")


MIXED = {"verdict": "COMMENT", "summary": "s", "findings": [
    {"severity": "QUESTION", "title": "Q1"},
    {"severity": "P3", "title": "T3"},
    {"severity": "P1", "in_pr": False, "title": "ADJ", "file": "other.py", "line": 3},
    {"severity": "P2", "title": "T2", "evidence": "line 4"},
    {"severity": "P1", "title": "T1"},
]}


def test_render_report_md_order_and_adjacent_section():
    md = render_report_md(MIXED)
    order = [md.index(t) for t in ("### 🔴 P1 — T1", "### 🟡 P2 — T2", "### ⚪ P3 — T3", "### ❓ QUESTION — Q1",
                                   "## Adjacent issues (not in this PR)", "ADJ")]
    assert order == sorted(order)
    assert "**Evidence:** line 4" in md


def test_slack_text_order_and_adjacent_section():
    text = _build_slack_text(MIXED)
    order = [text.index(t) for t in ("*P1* — T1", "*P2* — T2", "*P3* — T3", "*QUESTION* — Q1", "*Adjacent issues (not in this PR):*", "ADJ")]
    assert order == sorted(order)


def test_unknown_severity_raises():
    bad = {"verdict": "COMMENT", "findings": [{"severity": "HIGH", "title": "x"}]}
    with pytest.raises(ValueError, match="P1, P2, P3, QUESTION"):
        render_report_md(bad)
    with pytest.raises(ValueError):
        _build_slack_text(bad)


def test_render_report_html_is_html():
    md = render_report_md(SAMPLE_FINDINGS)
    html = render_report_html(SAMPLE_FINDINGS, md)
    assert html.startswith("<!DOCTYPE html>")
    assert "REQUEST_CHANGES" in html


def test_main_writes_report_files(tmp_workspace, monkeypatch):
    """post_findings always writes review_report.md and review_report.html."""
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_CHANNEL", "my-channel")

    findings_path = tmp_workspace / "findings.json"
    import json
    findings_path.write_text(json.dumps(SAMPLE_FINDINGS))

    from click.testing import CliRunner
    runner = CliRunner()
    result = runner.invoke(main, ["--findings", str(findings_path)])
    assert result.exit_code == 0
    assert (tmp_workspace / "reports" / "report.md").exists()
    assert (tmp_workspace / "reports" / "report.html").exists()


@patch("scripts.review.post_findings.requests.post")
def test_main_exits_0_on_success(mock_post, tmp_workspace, monkeypatch):
    """post_findings exits 0 after successfully posting to Slack."""
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "my-channel")
    monkeypatch.setenv("SLACK_THREAD_TS", "1234567890.123")

    findings_path = tmp_workspace / "findings.json"
    findings_path.write_text(json.dumps(SAMPLE_FINDINGS))

    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.json.return_value = {"ok": True, "ts": "9999.000"}
    mock_post.return_value = mock_resp

    runner = CliRunner()
    result = runner.invoke(main, ["--findings", str(findings_path)])
    assert result.exit_code == 0

    call_kwargs = mock_post.call_args.kwargs
    payload = call_kwargs.get("json", {})
    assert payload["channel"] == "my-channel"
    assert payload["thread_ts"] == "1234567890.123"

    result_file = tmp_workspace / "reports" / "post_result.json"
    assert result_file.exists()
    data = json.loads(result_file.read_text())
    assert data["status"] == "POSTED"


@patch("scripts.review.post_findings.requests.post")
def test_main_exits_0_on_slack_error(mock_post, tmp_workspace, monkeypatch):
    """post_findings exits 0 even when Slack returns an API error (non-fatal)."""
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "my-channel")

    findings_path = tmp_workspace / "findings.json"
    findings_path.write_text(json.dumps(SAMPLE_FINDINGS))

    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.json.return_value = {"ok": False, "error": "channel_not_found"}
    mock_post.return_value = mock_resp

    runner = CliRunner()
    result = runner.invoke(main, ["--findings", str(findings_path)])
    assert result.exit_code == 0

    result_file = tmp_workspace / "reports" / "post_result.json"
    data = json.loads(result_file.read_text())
    assert data["status"] == "FAILED"


def test_main_exits_0_when_no_slack_token(tmp_workspace, monkeypatch):
    """post_findings exits 0 (skipped) when SLACK_BOT_TOKEN is absent."""
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_CHANNEL", "my-channel")

    findings_path = tmp_workspace / "findings.json"
    findings_path.write_text(json.dumps(SAMPLE_FINDINGS))

    runner = CliRunner()
    result = runner.invoke(main, ["--findings", str(findings_path)])
    assert result.exit_code == 0

    result_file = tmp_workspace / "reports" / "post_result.json"
    data = json.loads(result_file.read_text())
    assert data["status"] == "SKIPPED"


def test_artifact_link_uses_by_job_endpoint(tmp_workspace, monkeypatch):
    """Slack message artifact link uses the by-job endpoint with task filter."""
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_CHANNEL", "my-channel")
    monkeypatch.setenv("FORMICARY_PUBLIC_URL", "https://formicary.example.com")
    monkeypatch.setenv("JOB_ID", "job-review-001")

    findings_path = tmp_workspace / "findings.json"
    findings_path.write_text(json.dumps(SAMPLE_FINDINGS))

    runner = CliRunner()
    result = runner.invoke(main, ["--findings", str(findings_path)])
    assert result.exit_code == 0

    msg_file = tmp_workspace / "reports" / "slack_message.txt"
    assert msg_file.exists()
    text = msg_file.read_text()
    assert "dashboard/jobs/requests/job-review-001#reports" in text
    assert "dashboard/jobs/requests/job-review-001" in text


def test_artifact_link_absent_without_config(tmp_workspace, monkeypatch):
    """Artifact link is not present when FORMICARY_PUBLIC_URL is absent."""
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("FORMICARY_PUBLIC_URL", raising=False)
    monkeypatch.delenv("JOB_ID", raising=False)
    monkeypatch.setenv("SLACK_CHANNEL", "my-channel")

    findings_path = tmp_workspace / "findings.json"
    findings_path.write_text(json.dumps(SAMPLE_FINDINGS))

    runner = CliRunner()
    result = runner.invoke(main, ["--findings", str(findings_path)])
    assert result.exit_code == 0

    msg_file = tmp_workspace / "reports" / "slack_message.txt"
    text = msg_file.read_text()
    assert "by-job" not in text


def test_main_handles_missing_findings(tmp_workspace, monkeypatch):
    """post_findings handles missing findings.json gracefully."""
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_workspace))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "my-channel")

    with patch("scripts.review.post_findings.requests.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"ok": True, "ts": "1.0"}
        mock_post.return_value = mock_resp

        runner = CliRunner()
        result = runner.invoke(main, ["--findings", str(tmp_workspace / "nonexistent.json")])

    assert result.exit_code == 0
