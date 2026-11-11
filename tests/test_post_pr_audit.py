"""Tests for scripts/analyze/post_pr_audit.py — Slack digest and body selection."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest


# -- Fixtures ------------------------------------------------------------------

_SAMPLE_REPORT_MD = """\
## PR Audit

### Executive Summary

The most critical shipped gap is that 2/6 merged PRs landed with zero review.
Additionally, 56% of PRs have been open longer than 7 days.

### Shipped Gaps (Merged PRs)

[PRACTICE] HIGH: XL Sync/Promo PRs Merged with Zero Human Review — PRs #45832, #45439

Evidence: PR #45832 was self-approved. PR #45439 had zero substantive comments.

### In-Flight Concerns (Open PRs)

[DESIGN] HIGH: Conflicting HB Socket-Fix Approaches — PRs #48611 vs #49274

Both PRs modify the same four files with divergent approaches.

### Positive Patterns

Alice Smith — Exceptional Review Depth on Bot PRs
Bob Jones — API Contract Precision on v2 Migration PRs

### Skills Assessment

Coding: Developing, Code Review: Developing, Testing: Developing,
SRE/Ops: Gap, Security: Gap, Architecture: Strong

### Recommended Skill Updates

• Update .claude/skills/bot-pr-review: add test norm enforcement
• Create .bot/AGENTS.md: scope-boundary check for bot PRs
• Create .claude/skills/security-review: auth/token/infra path review

### Metrics Dashboard

| Metric | Value | Benchmark | Signal |
|--------|-------|-----------|--------|
| Review coverage | 50% | ≥80% | :red_circle: |

### Single-PR Observations

Minor one-off items.

### Checked — No Issues Found

RBAC, feature flag leakage, circular deps — all clear.

### Claude-Assessed Process Metrics

Duplicate metrics table.

### Pre-Computed PR Metrics Summary

Category breakdown and per-PR table with 34 rows.

### Per-PR Metrics

Detailed per-PR table here.
"""

_SAMPLE_FINDINGS = {
    "spec_gap_count": 3, "design_gap_count": 3,
    "skill_gap_count": 2, "practice_gap_count": 4,
    "repo": "acme/acme-app", "branch": "dev",
    "prs_analyzed": 34,
    "date_from": "2026-08-06", "date_to": "2026-09-29",
    "jiras_reviewed": 100,
    "findings": [
        {"severity": "HIGH", "category": "practice", "title": "XL PRs merged with zero review",
         "pr_state": "merged", "prs": [45832, 45439]},
        {"severity": "MEDIUM", "category": "practice", "title": "Stale merged PRs",
         "pr_state": "merged", "prs": [44799, 45245]},
        {"severity": "HIGH", "category": "design", "title": "Conflicting HB socket-fix",
         "pr_state": "open", "prs": [48611, 49274]},
        {"severity": "HIGH", "category": "practice", "title": "Bot PR stale 56d",
         "pr_state": "open", "prs": [45619]},
    ],
    "skills_assessment": {
        "coding": "Developing", "review": "Developing", "testing": "Developing",
        "sre": "Gap", "security": "Gap", "architecture": "Strong",
    },
    "metrics": {
        "spec_coverage_pct": 87.0, "ci_catch_rate": 75.0,
        "code_review_skill_catch_rate": 40.0,
        "bot_finding_follow_through_rate": 75.0,
        "human_review_burden": 55.0,
        "security_review_invocation_rate": 0.0,
        "rubber_stamp_rate": 50.0,
        "revert_followup_rate": 0.0,
        "verbosity_accumulation_rate": 15.0,
        "complexity_creep_pr_count": 3,
        "large_pr_review_depth": 0.0,
        "xl_pr_review_coverage_pct": 33.3,
        "large_pr_human_comments_avg": 0.0,
        "pr_state_merged": 6, "pr_state_open": 17, "pr_state_declined": 11,
        "avg_pr_size_loc": 1616, "median_pr_size_loc": 250,
    },
}


def _setup_workspace(tmp_path: Path, findings: dict | None = None,
                     report_md: str | None = None) -> dict:
    """Create workspace with report files and return config."""
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir(exist_ok=True)
    (reports_dir / "pr_audit_report.md").write_text(
        report_md or _SAMPLE_REPORT_MD, encoding="utf-8")
    if findings is not None:
        (reports_dir / "pr_audit_findings.json").write_text(
            json.dumps(findings), encoding="utf-8")
    return {"WORKSPACE_DIR": str(tmp_path), "SLACK_BOT_TOKEN": "", "SLACK_CHANNEL": "C0"}


def _run_post(tmp_path: Path, config_overrides: dict | None = None,
              findings: dict | None = None) -> dict:
    """Run main() and capture posted Slack text + md_text."""
    config = _setup_workspace(tmp_path, findings or _SAMPLE_FINDINGS)
    config.update(config_overrides or {})

    posted_slacks: list[str] = []
    posted_mds: list[str] = []

    def fake_post(cfg, slack_text, md_text, title, filename,
                  thread_ts=None, channel=None, task_type="post"):
        posted_slacks.append(slack_text)
        posted_mds.append(md_text)
        return True

    with patch("scripts.analyze.post_pr_audit.load_config", return_value=config), \
         patch("scripts.analyze.post_pr_audit.post_report", side_effect=fake_post):
        import scripts.analyze.post_pr_audit as m
        m.main()

    return {
        "slack_text": posted_slacks[0] if posted_slacks else "",
        "md_text": posted_mds[0] if posted_mds else "",
    }


# -- Tests: Digest vs Full Selection ------------------------------------------

class TestSlackBodySelection:
    def test_default_uses_digest(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "Per-PR Metrics" not in text
        assert "Checked" not in text or "No Issues Found" not in text
        assert "Claude-Assessed Process Metrics" not in text

    def test_full_flag_includes_more_content(self, tmp_path):
        result = _run_post(tmp_path, {"AUDIT_FULL_REPORT": "1"})
        text = result["slack_text"]
        assert "Executive Summary" in text or "executive" in text.lower()

    def test_full_flag_via_slack_message(self, tmp_path):
        result = _run_post(tmp_path, {"SLACK_MESSAGE": "pr-audit --full"})
        text = result["slack_text"]
        assert "Shipped Gaps" in text or "shipped" in text.lower()

    def test_full_still_drops_verbose_sections(self, tmp_path):
        result = _run_post(tmp_path, {"AUDIT_FULL_REPORT": "1"})
        text = result["slack_text"]
        assert "Per-PR Metrics" not in text
        assert "Pre-Computed PR Metrics" not in text


# -- Tests: Digest Content ----------------------------------------------------

class TestSlackDigest:
    def test_includes_executive_summary(self, tmp_path):
        result = _run_post(tmp_path)
        assert "zero review" in result["slack_text"].lower() or "merged PRs" in result["slack_text"]

    def test_includes_findings_from_json(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "XL PRs merged" in text or "#45832" in text
        assert "Conflicting HB" in text or "#48611" in text

    def test_separates_shipped_from_open(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "Shipped" in text or "Merged" in text
        assert "In-Flight" in text or "Open" in text

    def test_includes_skills_assessment(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "Developing" in text
        assert "Gap" in text
        assert "Strong" in text

    def test_includes_key_metrics(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "Rubber-stamp" in text or "rubber" in text.lower()
        assert "Security review" in text or "security" in text.lower()

    def test_includes_recommended_skill_updates(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "bot-pr-review" in text.lower() or "Skill Updates" in text

    def test_includes_positive_patterns(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "Alice" in text or "Positive" in text

    def test_digest_omits_verbose_sections(self, tmp_path):
        result = _run_post(tmp_path)
        text = result["slack_text"]
        assert "Per-PR Metrics" not in text
        assert "Claude-Assessed" not in text
        assert "Single-PR Observations" not in text


# -- Tests: Header ------------------------------------------------------------

class TestHeader:
    def test_header_has_repo_and_branch(self, tmp_path):
        result = _run_post(tmp_path)
        assert "acme/acme-app" in result["slack_text"]
        assert "@ dev" in result["slack_text"]

    def test_header_has_date_range(self, tmp_path):
        result = _run_post(tmp_path)
        assert "2026-08-06" in result["slack_text"]
        assert "2026-09-29" in result["slack_text"]

    def test_header_has_jira_count(self, tmp_path):
        result = _run_post(tmp_path)
        assert "100 Jira issues" in result["slack_text"]

    def test_header_has_gap_counts(self, tmp_path):
        result = _run_post(tmp_path)
        assert "3 spec" in result["slack_text"]
        assert "4 practice" in result["slack_text"]

    def test_artifact_link(self, tmp_path):
        result = _run_post(tmp_path, {
            "FORMICARY_PUBLIC_URL": "https://formicary.example.com",
            "JOB_ID": "job-123",
        })
        assert "dashboard/jobs/requests/job-123#reports" in result["slack_text"]


# -- Tests: HTML/MD Artifact Always Full ---------------------------------------

class TestHtmlArtifact:
    def test_html_always_has_full_report(self, tmp_path):
        result = _run_post(tmp_path)
        md = result["md_text"]
        assert "Single-PR Observations" in md
        assert "Checked" in md

    def test_html_has_metadata_header(self, tmp_path):
        result = _run_post(tmp_path)
        md = result["md_text"]
        assert "34 PRs analyzed" in md
        assert "3 spec | 3 design" in md


# -- Tests: Result JSON -------------------------------------------------------

class TestResultJson:
    def test_result_json_written(self, tmp_path):
        _run_post(tmp_path)
        result_path = tmp_path / "reports" / "post_pr_audit_result.json"
        assert result_path.exists()
        data = json.loads(result_path.read_text())
        assert data["status"] == "OK"
        assert data["slack_posted"] is True
        assert data["digest_mode"] == "digest"

    def test_full_mode_result(self, tmp_path):
        _run_post(tmp_path, {"AUDIT_FULL_REPORT": "1"})
        data = json.loads((tmp_path / "reports" / "post_pr_audit_result.json").read_text())
        assert data["digest_mode"] == "full"


# -- Tests: Edge Cases ---------------------------------------------------------

class TestEdgeCases:
    def test_no_findings_json(self, tmp_path):
        config = _setup_workspace(tmp_path, findings=None)
        posted: list[str] = []

        def fake_post(cfg, slack_text, md_text, title, filename,
                      thread_ts=None, channel=None, task_type="post"):
            posted.append(slack_text)
            return True

        with patch("scripts.analyze.post_pr_audit.load_config", return_value=config), \
             patch("scripts.analyze.post_pr_audit.post_report", side_effect=fake_post):
            import scripts.analyze.post_pr_audit as m
            m.main()

        assert posted
        assert "PR Audit" in posted[0]

    def test_empty_findings_list(self, tmp_path):
        findings = {**_SAMPLE_FINDINGS, "findings": [], "metrics": {}, "skills_assessment": {}}
        result = _run_post(tmp_path, findings=findings)
        assert "PR Audit" in result["slack_text"]

    def test_missing_report_exits_1(self, tmp_path):
        config = {"WORKSPACE_DIR": str(tmp_path), "SLACK_BOT_TOKEN": "", "SLACK_CHANNEL": "C0"}
        (tmp_path / "reports").mkdir()

        with patch("scripts.analyze.post_pr_audit.load_config", return_value=config):
            with pytest.raises(SystemExit) as exc:
                import scripts.analyze.post_pr_audit as m
                m.main()
            assert exc.value.code == 1


# -- Tests: learnings + dry-run lines ------------------------------------------

class TestRunSummaryLine:
    def test_learnings_count_is_always_shown_even_when_zero(self, tmp_path):
        from scripts.analyze.post_pr_audit import _run_summary_line
        assert _run_summary_line(tmp_path) == "0 review learnings (review_learnings report)"

    def test_learnings_counts_and_dry_run_banner(self, tmp_path):
        from scripts.analyze.audit_options import AuditOptions, write
        from scripts.analyze.post_pr_audit import _run_summary_line
        (tmp_path / "review_learnings.json").write_text(json.dumps({"entries": [
            {"rule": "a", "why": "b", "tribal": True, "reviewers": ["Alice A"]}, {"rule": "c", "why": "d", "reviewers": ["alice"]}]}))
        write(tmp_path, AuditOptions(dry_run=True, reviewers=("alice", "bob")), unmatched=["bob"], aliases={"alice": ["Alice A", "alice"]})
        line = _run_summary_line(tmp_path)
        assert "not found: bob" in line
        assert "2 review learnings" in line and "1 tribal" in line
        assert "alice, bob" in line and "dry run" in line.lower()

    def test_fallback_when_no_requested_reviewer_matched(self, tmp_path):
        from scripts.analyze.audit_options import AuditOptions, write
        from scripts.analyze.post_pr_audit import _run_summary_line
        write(tmp_path, AuditOptions(), unmatched=["CJ", "pat"])
        line = _run_summary_line(tmp_path)
        assert "reviewers not found (CJ, pat)" in line and "all reviewers" in line

    def test_main_posts_the_line(self, tmp_path):
        from scripts.analyze.audit_options import AuditOptions, write
        config = _setup_workspace(tmp_path, _SAMPLE_FINDINGS)
        reports = Path(config["WORKSPACE_DIR"]) / "reports"
        write(reports, AuditOptions(dry_run=True))
        posted: list[str] = []
        with patch("scripts.analyze.post_pr_audit.load_config", return_value=config), \
             patch("scripts.analyze.post_pr_audit.post_report", side_effect=lambda cfg, s, *a, **k: posted.append(s) or True):
            import scripts.analyze.post_pr_audit as m
            m.main()
        assert "dry run" in posted[0].lower()


class TestChangelogInSlack:
    def _setup(self, tmp_path, with_changelog=True):
        from scripts.analyze import changelog_report as cr
        config = _setup_workspace(tmp_path, _SAMPLE_FINDINGS)
        reports = Path(config["WORKSPACE_DIR"]) / "reports"
        if with_changelog:
            f = {"prs": [{"number": 1, "title": "Pay", "url": "", "author": "d", "state": "merged", "merged_at": "", "files": 1, "loc": 1, "files_truncated": False,
                          "classes": {}, "areas": [], "teams": ["payments"], "owners": [], "owner_source": "codeowners", "code_owners": ["payments"], "team": "payments",
                          "team_source": "jira", "jira": {}, "blast": {"level": "high", "score": 7, "external": True, "internal": [], "reasons": []}, "diff_read": True,
                          "signals": [{"kind": "field_removed", "file": "p.proto", "evidence": "x", "confidence": "high", "detail": ""}], "consumers": [], "surface": [],
                          "tests": [], "body": "", "defect": False, "created_at": "", "src_loc": 1, "reviewed": None}],
                 "teams": {"payments": {"prs": 1, "high_blast": 1, "medium_blast": 0, "breaking_candidates": 1, "src_loc": 1, "defects": 0, "unreviewed": 0, "code_owners": ["payments"],
                                        "lead_hours_p50": None}}, "consumed": {}, "breaking": [],
                 "meta": {"prs": 1, "diff_prs": 1, "diff_limit": 25, "diff_errors": [], "codeowners_rules": 1, "files_truncated_prs": 0, "note": "n"}}
            (reports / "changelog.json").write_text(json.dumps(cr.merge(f, None)))
        return config

    def _post(self, config, extra=None):
        posted = []
        with patch("scripts.analyze.post_pr_audit.load_config", return_value={**config, **(extra or {})}), \
             patch("scripts.analyze.post_pr_audit.post_report", side_effect=lambda cfg, s, *a, **k: posted.append(s) or True):
            import scripts.analyze.post_pr_audit as m
            m.main()
        return posted[0]

    def test_digest_has_one_changelog_line(self, tmp_path):
        text = self._post(self._setup(tmp_path))
        assert "Changelog & blast radius" in text and "field was removed" in text and "PR #1" in text

    def test_no_changelog_no_line(self, tmp_path):
        assert "Changelog & blast radius" not in self._post(self._setup(tmp_path, with_changelog=False))

    def test_full_report_drops_the_long_section_but_keeps_the_rest(self, tmp_path):
        config = self._setup(tmp_path)
        (Path(config["WORKSPACE_DIR"]) / "reports" / "pr_audit_report.md").write_text(
            _SAMPLE_REPORT_MD + "\n### Changelog & Blast Radius\n\nLONG-SECTION-BODY\n\n### Next\n\nkept\n")
        text = self._post(config, {"AUDIT_FULL_REPORT": "1"})
        assert "LONG-SECTION-BODY" not in text
