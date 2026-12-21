"""Tests for scripts/mq/report.py"""

import json
import pytest
import os
from pathlib import Path
from unittest.mock import patch

from scripts.mq.report import (
    _build_report, _build_mq_slack_summary, _generate_risk_heatmap_html,
    _read_json, _valley_of_calm_section,
)


class TestReadJson:
    def test_reads_valid(self, tmp_path):
        f = tmp_path / "test.json"
        f.write_text('{"key": "value"}')
        assert _read_json(f) == {"key": "value"}

    def test_missing_file(self, tmp_path):
        assert _read_json(tmp_path / "missing.json") is None

    def test_invalid_json(self, tmp_path):
        f = tmp_path / "bad.json"
        f.write_text("not json")
        assert _read_json(f) is None


class TestBuildReport:
    def test_empty_workspace(self, tmp_path):
        md, ctx = _build_report(tmp_path, "42", "Test Report")
        assert "# Test Report — PR #42" in md
        assert ctx == {}

    def test_scope_only(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({
            "scope": "billing",
            "blast_radius": "high",
            "changed_files": 12,
            "lines_changed": 450,
            "touches": ["auth/login.py"],
            "owners": ["@team-payments"],
        }))
        md, ctx = _build_report(tmp_path, "1", "Scope")
        assert "billing" in md
        assert "high" in md
        assert "Description" in md
        assert "can merge in dedicated lane" in md
        assert "security-sensitive" in md
        assert "auth/login.py" in md
        assert "auth/security/billing/infra" in md
        assert "@team-payments" in md
        assert ctx["SCOPE"] == "billing"
        assert ctx["BLAST_RADIUS"] == "high"

    def test_scope_cross_scope_description(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({
            "scope": "cross-scope",
            "blast_radius": "medium",
            "changed_files": 5,
            "lines_changed": 100,
        }))
        md, ctx = _build_report(tmp_path, "2", "Scope")
        assert "must serialize" in md
        assert "test independently" in md

    def test_risk_score(self, tmp_path):
        (tmp_path / "risk_score.json").write_text(json.dumps({
            "tier": "HIGH",
            "score": 42.5,
            "requires_human_approval": True,
            "dimensions": {"size": 5, "sensitive_paths": 8},
            "weights": {"size": 1.5, "sensitive_paths": 2.5},
            "additions": 300,
            "deletions": 50,
            "changed_files": 10,
            "has_historical_data": False,
        }))
        md, ctx = _build_report(tmp_path, "", "Risk")
        assert "HIGH" in md
        assert "42.5" in md
        assert "Human approval required" in md
        assert "Evidence" in md
        assert "Description" not in md  # removed for Slack verbosity
        assert "350 lines" in md
        assert "no sensitive files" in md
        assert ctx["RISK_TIER"] == "HIGH"
        assert ctx["RISK_SCORE"] == "42.5"

    def test_risk_score_with_evidence(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({
            "scope": "api", "blast_radius": "medium",
            "changed_files": 4, "lines_changed": 54,
            "touches": ["auth/token.py", "security/rbac.py"],
        }))
        (tmp_path / "risk_score.json").write_text(json.dumps({
            "tier": "MEDIUM",
            "score": 25.5,
            "requires_human_approval": False,
            "dimensions": {
                "size": 3, "file_count": 2, "blast_radius": 5,
                "sensitive_paths": 5, "test_coverage": 4, "historical": 3,
            },
            "weights": {"size": 1.5, "file_count": 1.0, "blast_radius": 2.0,
                        "sensitive_paths": 2.5, "test_coverage": 1.5, "historical": 1.0},
            "additions": 40,
            "deletions": 14,
            "changed_files": 4,
            "scope": "api",
            "has_historical_data": False,
        }))
        md, ctx = _build_report(tmp_path, "99", "Full Risk")
        assert "54 lines (+40/−14)" in md
        assert "4 files changed" in md
        assert "blast=medium, scope=api" in md
        assert "2 sensitive files: auth/token.py, security/rbac.py" in md
        assert "no defect history available" in md
        assert "Score breakdown" in md
        assert "Requires human approval" not in md

    def test_risk_score_historical_with_data(self, tmp_path):
        (tmp_path / "risk_score.json").write_text(json.dumps({
            "tier": "LOW",
            "score": 10.0,
            "requires_human_approval": False,
            "dimensions": {"historical": 6},
            "weights": {"historical": 1.0},
            "additions": 10, "deletions": 5, "changed_files": 1,
            "has_historical_data": True,
        }))
        md, ctx = _build_report(tmp_path, "", "Hist")
        assert "from defect_history.json" in md
        assert "no defect history" not in md

    def test_test_impact(self, tmp_path):
        (tmp_path / "test_impact.json").write_text(json.dumps({
            "total_tests": 1200,
            "selected_tests": 180,
            "reduction_pct": 85.0,
            "shards": [{"shard_id": "0"}, {"shard_id": "1"}],
            "unmapped_files": ["config.yaml"],
        }))
        md, ctx = _build_report(tmp_path, "5", "Impact")
        assert "180" in md
        assert "1200" in md
        assert "85" in md
        assert "config.yaml" in md
        assert ctx["TEST_REDUCTION_PCT"] == "85"

    def test_test_summary(self, tmp_path):
        (tmp_path / "test_summary.json").write_text(json.dumps({
            "passed": 178,
            "failed": 2,
            "skipped": 0,
            "total": 180,
            "shards": 4,
            "wall_clock_s": 48.5,
            "status": "FAIL",
        }))
        md, ctx = _build_report(tmp_path, "", "Summary")
        assert "178" in md
        assert "2 failed" in md
        assert ctx["TEST_STATUS"] == "FAIL"
        assert ctx["TESTS_PASSED"] == "178"
        assert ctx["TESTS_FAILED"] == "2"

    def test_shard_results_aggregated(self, tmp_path):
        for i in range(3):
            (tmp_path / f"shard_result_{i}.json").write_text(json.dumps({
                "shard_id": str(i),
                "passed": 10,
                "failed": 0,
                "skipped": 1,
                "duration_s": 20 + i,
            }))
        md, ctx = _build_report(tmp_path, "", "Shards")
        assert "30" in md  # 10*3 passed
        assert ctx["TESTS_PASSED"] == "30"
        assert ctx["TEST_STATUS"] == "PASS"

    def test_shard_results_with_failures(self, tmp_path):
        for i in range(2):
            (tmp_path / f"shard_result_{i}.json").write_text(json.dumps({
                "shard_id": str(i),
                "passed": 8,
                "failed": 2,
                "skipped": 0,
                "duration_s": 15,
            }))
        md, ctx = _build_report(tmp_path, "", "Fail")
        assert ctx["TEST_STATUS"] == "FAIL"
        assert ctx["TESTS_FAILED"] == "4"
        assert ctx["TESTS_PASSED"] == "16"

    def test_gate_decision(self, tmp_path):
        (tmp_path / "gate_result.json").write_text(json.dumps({
            "needs_approval": True,
            "reason": "risk score 45 >= 30",
            "findings_count": 3,
        }))
        md, ctx = _build_report(tmp_path, "", "Gate")
        assert "approval required" in md.lower()
        assert "risk score" in md
        assert ctx["GATE_APPROVAL"] == "true"

    def test_review_findings(self, tmp_path):
        (tmp_path / "review_result.json").write_text(json.dumps({
            "verdict": "DONE_WITH_CONCERNS",
            "findings": [
                {"severity": "P1", "category": "security",
                 "file": "auth/login.py", "line": 45,
                 "summary": "SQL injection via unsanitized input"},
                {"severity": "P2", "category": "correctness",
                 "file": "api/handler.py", "line": 123,
                 "summary": "Off-by-one in pagination loop"},
                {"severity": "P3", "category": "test-coverage",
                 "file": "billing/charge.py", "line": 0,
                 "summary": "No tests for refund path"},
            ],
        }))
        md, ctx = _build_report(tmp_path, "", "ReviewFindings")
        assert "## Review Findings" in md
        assert "DONE_WITH_CONCERNS" in md
        assert "P1" in md
        assert "SQL injection" in md
        assert ctx["REVIEW_VERDICT"] == "DONE_WITH_CONCERNS"
        assert ctx["REVIEW_FINDINGS_COUNT"] == "3"
        assert ctx["REVIEW_P1"] == "1"
        assert ctx["REVIEW_P2"] == "1"

    def test_review_findings_adjacent_and_question(self, tmp_path):
        (tmp_path / "findings.json").write_text(json.dumps({"verdict": "COMMENT", "findings": [
            {"severity": "P1", "in_pr": False, "title": "Elsewhere bug", "file": "x.py"},
            {"severity": "QUESTION", "title": "Does it run in mode Y"},
            {"severity": "P2", "title": "No timeout"},
        ]}))
        md, ctx = _build_report(tmp_path, "", "Adj")
        assert "1 P2, 1 QUESTION" in md and "1 adjacent (not in this PR)" in md and "P1 (adjacent)" in md
        assert md.index("No timeout") < md.index("Elsewhere bug")
        assert (ctx["REVIEW_FINDINGS_COUNT"], ctx["REVIEW_P1"], ctx["REVIEW_P2"]) == ("2", "0", "1")

    def test_review_findings_with_gate(self, tmp_path):
        (tmp_path / "review_result.json").write_text(json.dumps({
            "verdict": "BLOCKED",
            "findings": [
                {"severity": "P1", "category": "security",
                 "file": "src/auth.py", "line": 10,
                 "summary": "Hardcoded secret in source"},
            ],
        }))
        (tmp_path / "gate_result.json").write_text(json.dumps({
            "needs_approval": True,
            "reason": "P1 findings",
            "risk_score": 55.0,
            "risk_tier": "HIGH",
            "has_p1_findings": True,
            "findings_count": 1,
        }))
        md, ctx = _build_report(tmp_path, "", "ReviewGate")
        assert "## Review Findings" in md
        assert "## Gate Decision" in md
        assert "BLOCKED" in md
        assert "P1" in md
        assert "approval required" in md.lower()
        assert ctx["REVIEW_VERDICT"] == "BLOCKED"
        assert ctx["GATE_APPROVAL"] == "true"

    def test_lane_groups(self, tmp_path):
        (tmp_path / "lane_groups.json").write_text(json.dumps({
            "lanes": [
                {"lane_id": "main/low", "prs": [
                    {"pr_number": 1, "blast_radius": "low", "title": "billing fix",
                     "category": "backend", "pr_type": "bug", "age_hours": 5.0,
                     "ci_status": "none", "approval_count": 1, "reviewer_count": 2, "url": ""},
                    {"pr_number": 2, "blast_radius": "low", "title": "auth update",
                     "category": "api", "pr_type": "feature", "age_hours": 3.0,
                     "ci_status": "none", "approval_count": 0, "reviewer_count": 1, "url": ""},
                ]},
                {"lane_id": "dev/low", "prs": [
                    {"pr_number": 3, "blast_radius": "low", "title": "refactor",
                     "category": "backend", "pr_type": "unknown", "age_hours": 1.0,
                     "ci_status": "none", "approval_count": 0, "reviewer_count": 0, "url": ""},
                ]},
            ]
        }))
        md, ctx = _build_report(tmp_path, "", "Lanes")
        assert "**2 lanes**" in md
        assert "main" in md
        assert "#1" in md or "[#1]" in md
        assert ctx["LANE_COUNT"] == "2"
        assert ctx["QUEUED_PRS"] == "3"

    def test_full_pipeline(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({
            "scope": "api", "blast_radius": "low",
            "changed_files": 3, "lines_changed": 40,
        }))
        (tmp_path / "risk_score.json").write_text(json.dumps({
            "tier": "LOW", "score": 8.5,
            "requires_human_approval": False, "dimensions": {},
        }))
        (tmp_path / "test_impact.json").write_text(json.dumps({
            "total_tests": 500, "selected_tests": 25,
            "reduction_pct": 95.0, "shards": [{"shard_id": "0"}],
            "unmapped_files": [],
        }))
        (tmp_path / "test_summary.json").write_text(json.dumps({
            "passed": 25, "failed": 0, "total": 25,
            "shards": 1, "wall_clock_s": 12.3, "status": "PASS",
        }))
        md, ctx = _build_report(tmp_path, "42", "Pipeline")
        assert "## PR Metrics" in md and "## Scope" not in md
        assert "## Risk Score" in md
        assert "## Test Impact Analysis" in md
        assert "## Test Results" in md
        assert ctx["SCOPE"] == "api"
        assert ctx["RISK_TIER"] == "LOW"
        assert ctx["TEST_STATUS"] == "PASS"

    def test_shard_performance_table(self, tmp_path):
        for i, dur in enumerate([30.5, 15.2, 22.8]):
            (tmp_path / f"shard_result_{i}.json").write_text(json.dumps({
                "shard_id": str(i),
                "passed": 10,
                "failed": 0,
                "skipped": 1,
                "duration_s": dur,
                "status": "passed",
                "slow_tests": [
                    {"name": f"tests/test_{i}.py::test_slow", "duration_s": dur / 2},
                ],
            }))
        (tmp_path / "test_summary.json").write_text(json.dumps({
            "passed": 30, "failed": 0, "total": 30,
            "shards": 3, "wall_clock_s": 30.5, "status": "PASS",
        }))
        md, ctx = _build_report(tmp_path, "1", "Shard Test")
        assert "### Shard Performance" in md
        assert "Parallel speedup" in md
        assert "30.5s" in md
        assert "### Slowest Tests" in md
        assert "test_slow" in md

    def test_shard_performance_not_shown_for_single_shard(self, tmp_path):
        (tmp_path / "shard_result_0.json").write_text(json.dumps({
            "shard_id": "0", "passed": 5, "failed": 0, "skipped": 0,
            "duration_s": 10.0, "status": "passed", "slow_tests": [],
        }))
        (tmp_path / "test_summary.json").write_text(json.dumps({
            "passed": 5, "failed": 0, "total": 5,
            "shards": 1, "wall_clock_s": 10.0, "status": "PASS",
        }))
        md, ctx = _build_report(tmp_path, "1", "Single Shard")
        assert "### Shard Performance" not in md


class TestContractTestReport:
    def test_renders_contract_summary(self, tmp_path):
        (tmp_path / "contract_test_summary.json").write_text(json.dumps({
            "pr_number": "42",
            "contract_breaking_changes": 0,
            "fuzz_iterations": 27,
            "fuzz_findings": 2,
            "critical_findings": 1,
            "endpoints_scanned": 9,
            "probe_types": ["SQLi", "path-traversal", "credential-exposure"],
            "status": "FAIL",
        }))
        md, ctx = _build_report(tmp_path, "42", "Contract Test")
        assert "Contract + Fuzz Security Testing" in md
        assert "FAIL" in md
        assert "❌" in md
        assert "27" in md
        assert "2" in md
        assert "9" in md  # endpoints scanned
        assert "SQLi" in md
        assert "credential-exposure" in md
        assert ctx["CONTRACT_STATUS"] == "FAIL"
        assert ctx["CONTRACT_FINDINGS"] == "2"
        assert ctx["CONTRACT_CRITICAL"] == "1"

    def test_renders_pass_status(self, tmp_path):
        (tmp_path / "contract_test_summary.json").write_text(json.dumps({
            "status": "PASS",
            "fuzz_iterations": 18,
            "fuzz_findings": 0,
            "critical_findings": 0,
            "contract_breaking_changes": 0,
        }))
        md, ctx = _build_report(tmp_path, "99", "Contract Test")
        assert "PASS" in md
        assert "✅" in md
        assert ctx["CONTRACT_STATUS"] == "PASS"

    def test_no_contract_section_when_file_absent(self, tmp_path):
        md, ctx = _build_report(tmp_path, "1", "Test")
        assert "Contract + Fuzz Security Testing" not in md
        assert "CONTRACT_STATUS" not in ctx


def _make_prs(n, pr_type="feature", ci_status="none", blast_radius="low",
              age_hours=2.0, risk_tier="low", is_hotspot=False):
    return [
        {
            "pr_number": i + 1,
            "blast_radius": blast_radius,
            "title": f"PR {i + 1}",
            "category": "backend",
            "pr_type": pr_type,
            "age_hours": age_hours,
            "ci_status": ci_status,
            "approval_count": 1,
            "reviewer_count": 1,
            "risk_tier": risk_tier,
            "risk_score": 10.0,
            "is_hotspot": is_hotspot,
            "author": "dev",
            "url": "",
        }
        for i in range(n)
    ]


class TestDeploymentRiskSection:
    def test_deployment_section_defaults_to_weekly_train(self):
        prs = _make_prs(10)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEPLOYMENT_PROFILE", None)
            result = _valley_of_calm_section(prs)
        assert "Deployment Risk Position" in result
        assert "weekly-train" in result

    def test_deployment_section_defaults_when_empty_profile(self):
        prs = _make_prs(10)
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "  "}):
            result = _valley_of_calm_section(prs)
        assert "Deployment Risk Position" in result
        assert "weekly-train" in result

    def test_deployment_section_with_cd_profile(self):
        prs = _make_prs(8, pr_type="feature") + _make_prs(2, pr_type="bug")
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "cd"}):
            result = _valley_of_calm_section(prs)
        assert "Deployment Risk Position" in result
        assert "cd" in result
        assert "Release cadence" in result
        assert "Release train success" in result
        assert "Rollback feasibility" in result
        assert "Deployment maturity" in result

    def test_deployment_section_with_weekly_train(self):
        prs = _make_prs(45, pr_type="feature") + _make_prs(5, pr_type="bug")
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "weekly-train"}):
            result = _valley_of_calm_section(prs)
        assert "Deployment Risk Position" in result
        assert "weekly-train" in result
        assert "Releases stacked" in result

    def test_gauge_has_blue_marker(self):
        prs = _make_prs(10)
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "cd"}):
            result = _valley_of_calm_section(prs)
        assert "🔵" in result

    def test_rollback_trap_warning_with_manual_profile(self):
        prs = _make_prs(10)
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "manual"}):
            result = _valley_of_calm_section(prs)
        assert "Rollback trap" in result
        assert "roll-forward" in result.lower()

    def test_maturity_breakdown_table(self):
        prs = _make_prs(10)
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "daily-train"}):
            result = _valley_of_calm_section(prs)
        assert "Deployment maturity breakdown" in result
        assert "Automated Testing" in result
        assert "Canary Deployment" in result
        assert "Observability" in result

    def test_high_defect_rate_red_status(self):
        prs = _make_prs(3, pr_type="feature") + _make_prs(7, pr_type="bug")
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "weekly-train"}):
            result = _valley_of_calm_section(prs)
        assert "Calamity zone" in result or "Warning" in result

    def test_unknown_profile_no_deployment_section(self):
        prs = _make_prs(10)
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "nonexistent-preset"}):
            result = _valley_of_calm_section(prs)
        assert "Deployment Risk Position" not in result

    def test_empty_prs_no_section(self):
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "cd"}):
            result = _valley_of_calm_section([])
        assert result == ""

    def test_integration_via_build_report(self, tmp_path):
        prs = _make_prs(5, pr_type="feature") + _make_prs(1, pr_type="bug")
        (tmp_path / "lane_groups.json").write_text(json.dumps({
            "lanes": [{"lane_id": "main/low", "prs": prs}]
        }))
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "cd"}):
            md, ctx = _build_report(tmp_path, "1", "Deploy Test")
        assert "Deployment Risk Position" in md

    def test_heatmap_appears_in_output(self):
        prs = _make_prs(8, pr_type="feature") + _make_prs(2, pr_type="bug")
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "weekly-train"}):
            result = _valley_of_calm_section(prs)
        assert "Deployment Success Heatmap" in result
        assert "📍" in result

    def test_header_is_queue_health(self):
        prs = _make_prs(5)
        result = _valley_of_calm_section(prs)
        assert "## Queue Health" in result
        assert "Valley of Calm" not in result

    def test_health_labels_use_new_terminology(self):
        prs = _make_prs(10, age_hours=72.0)
        result = _valley_of_calm_section(prs)
        assert "Plateau of Misery" not in result
        assert "Degraded" not in result

    def test_stale_pr_table_has_status_column(self):
        prs = _make_prs(5, age_hours=400, is_hotspot=True)
        result = _valley_of_calm_section(prs)
        # Stale PR table now uses canonical columns from build_stale_pr_table()
        assert "| PR | Author | Age | Status | Risk |" in result

    def test_cfr_proxy_in_metrics_dashboard(self):
        # 4 bug PRs out of 10 total → 40% CFR proxy should appear in Metrics Dashboard
        prs = _make_prs(6, pr_type="feature") + _make_prs(4, pr_type="bug")
        result = _valley_of_calm_section(prs)
        assert "Defect Rate (proxy) | 40.0% (4/10)" in result
        assert "Change Failure Rate | n/a" in result   # no merged PRs: the real CFR says why it is absent

    def test_feature_bug_ratio_in_metrics_dashboard(self):
        prs = _make_prs(9, pr_type="feature") + _make_prs(1, pr_type="bug")
        result = _valley_of_calm_section(prs)
        assert "Feature:Bug Ratio" in result
        assert "9.0:1" in result

    def test_cfr_proxy_zero_when_no_bugs(self):
        prs = _make_prs(5, pr_type="feature")
        result = _valley_of_calm_section(prs)
        assert "Defect Rate (proxy) | 0.0% (0/5)" in result

    def test_dora_na_rows_present_for_open_only_queue(self):
        # Open PRs have no merged_at → DORA cannot be computed; N/A rows must appear
        prs = _make_prs(10, pr_type="feature")
        result = _valley_of_calm_section(prs)
        assert "Deployment Frequency" in result
        assert "n/a" in result and "Needs 3+ merged PRs" in result
        assert "Change Failure Rate" in result
        assert "Lead Time (P50)" in result
        assert "PR Survival Rate" in result

    def test_dora_na_rows_absent_when_merged_prs_present(self):
        # When PRs have merged_at, compute_throughput_metrics returns data → N/A rows NOT added
        prs = _make_prs(5, pr_type="feature")
        for p in prs:
            p["merged_at"] = "2026-09-01T10:00:00Z"
            p["state"] = "merged"
        result = _valley_of_calm_section(prs)
        # Real DORA values should appear instead of N/A placeholders
        assert "Requires merged PR history" not in result


class TestHeatZone:
    def test_zone_boundaries(self):
        from scripts.mq.report import heat_zone
        assert [heat_zone(x) for x in (1.0, 0.90, 0.899, 0.70, 0.699, 0.50, 0.499, 0.0)] == [
            "cell-ok", "cell-ok", "cell-warn", "cell-warn", "cell-danger", "cell-danger", "cell-bad", "cell-bad"]


class TestRiskHeatmapHtml:
    def _write_prs(self, tmp_path, n=20, bug_count=2):
        prs = _make_prs(n - bug_count, pr_type="feature") + _make_prs(bug_count, pr_type="bug")
        (tmp_path / "ready_prs.json").write_text(json.dumps(prs))
        return prs

    def test_generates_html_file(self, tmp_path):
        reports = tmp_path / "reports"
        reports.mkdir()
        self._write_prs(tmp_path)
        _generate_risk_heatmap_html(tmp_path, reports)
        heatmap = reports / "risk_heatmap.html"
        assert heatmap.exists()
        html = heatmap.read_text()
        assert "Risk Heatmap" in html
        assert "Defect Rate" in html

    def test_heatmap_has_color_zones(self, tmp_path):
        reports = tmp_path / "reports"
        reports.mkdir()
        self._write_prs(tmp_path)
        _generate_risk_heatmap_html(tmp_path, reports)
        html = (reports / "risk_heatmap.html").read_text()
        assert "cell-ok" in html   # green zone (>=90% success)
        assert "cell-bad" in html  # red zone (<50%)

    def test_heatmap_has_current_position(self, tmp_path):
        reports = tmp_path / "reports"
        reports.mkdir()
        self._write_prs(tmp_path, n=20, bug_count=2)
        _generate_risk_heatmap_html(tmp_path, reports)
        html = (reports / "risk_heatmap.html").read_text()
        assert "Your position" in html

    def test_no_heatmap_when_no_prs_file(self, tmp_path):
        reports = tmp_path / "reports"
        reports.mkdir()
        _generate_risk_heatmap_html(tmp_path, reports)
        assert not (reports / "risk_heatmap.html").exists()

    def test_no_heatmap_when_empty_prs(self, tmp_path):
        reports = tmp_path / "reports"
        reports.mkdir()
        (tmp_path / "ready_prs.json").write_text("[]")
        _generate_risk_heatmap_html(tmp_path, reports)
        assert not (reports / "risk_heatmap.html").exists()

    def test_heatmap_with_deployment_profile(self, tmp_path):
        reports = tmp_path / "reports"
        reports.mkdir()
        self._write_prs(tmp_path, n=50, bug_count=5)
        with patch.dict(os.environ, {"DEPLOYMENT_PROFILE": "weekly-train"}):
            _generate_risk_heatmap_html(tmp_path, reports)
        html = (reports / "risk_heatmap.html").read_text()
        assert "PRs/release: 50" in html

    def test_heatmap_shows_summary_stats(self, tmp_path):
        reports = tmp_path / "reports"
        reports.mkdir()
        self._write_prs(tmp_path, n=30, bug_count=3)
        _generate_risk_heatmap_html(tmp_path, reports)
        html = (reports / "risk_heatmap.html").read_text()
        assert "Queue size: 30" in html
        assert "Defect-proxy rate: 10.0%" in html


class TestPROverviewSection:
    """PR Overview section appears in pr-risk (single-PR) mode only."""

    def test_shows_title_and_description_when_present(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({
            "scope": "billing",
            "blast_radius": "low",
            "changed_files": 3,
            "lines_changed": 50,
            "title": "Fix null pointer in payment processor",
            "body": "## Problem\nPayment processor crashes on null user.\n\n## Solution\nAdd null guard.",
            "issue_ref": {"key": "PROJ-123", "url": "https://jira.example.com/browse/PROJ-123", "source": "jira"},
        }))
        md, _ = _build_report(tmp_path, "77", "Scope & Blast Radius")
        assert "## PR Overview" in md
        assert "Fix null pointer in payment processor" in md
        assert "Problem" in md
        assert "[PROJ-123](https://jira.example.com/browse/PROJ-123)" in md

    def test_shows_issue_link_without_url(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({
            "scope": "api",
            "blast_radius": "low",
            "changed_files": 2,
            "lines_changed": 30,
            "title": "Add rate limiting",
            "body": "",
            "issue_ref": {"key": "PROJ-456", "url": "", "source": "github"},
        }))
        md, _ = _build_report(tmp_path, "99", "Scope & Blast Radius")
        assert "## PR Overview" in md
        assert "PROJ-456" in md

    def test_no_overview_section_when_no_pr_metadata(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({
            "scope": "billing",
            "blast_radius": "low",
            "changed_files": 3,
            "lines_changed": 50,
        }))
        md, _ = _build_report(tmp_path, "1", "Scope")
        assert "## PR Overview" not in md

    def test_overview_absent_in_aggregate_mode(self, tmp_path):
        # Aggregate MQ reports have no scope.json — PR Overview must not appear
        md, _ = _build_report(tmp_path, "", "Merge Queue")
        assert "## PR Overview" not in md


class TestPrRiskMetricsDashboard:
    """PR-risk single-PR report shows exactly one 5-column metrics table."""

    def _scope(self, **kw):
        base = {
            "scope": "billing", "blast_radius": "medium",
            "changed_files": 8, "lines_changed": 250,
            "additions": 200, "deletions": 50,
            "created_at": "2026-09-25T10:00:00Z",
            "categories": ["backend"],
        }
        base.update(kw)
        return base

    def test_metrics_dashboard_present_with_scope(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps(self._scope()))
        (tmp_path / "risk_score.json").write_text(json.dumps({"tier": "MEDIUM", "score": 30, "requires_human_approval": False}))
        md, _ = _build_report(tmp_path, "42", "Scope & Blast Radius")
        assert "## PR Metrics" in md
        assert md.count("| Metric | Value | Benchmark | Signal | Description |") == 1   # one table, not Scope + Dashboard
        assert "## Scope" not in md and "## Metrics Dashboard" not in md

    def test_loc_changed_row_present(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps(self._scope()))
        md, _ = _build_report(tmp_path, "10", "Scope & Blast Radius")
        assert "LOC Changed" in md
        assert "250" in md

    def test_blast_radius_row_present(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps(self._scope()))
        md, _ = _build_report(tmp_path, "10", "Scope & Blast Radius")
        assert "Blast Radius" in md
        assert "medium" in md

    def test_pr_age_row_present(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps(self._scope()))
        md, _ = _build_report(tmp_path, "10", "Scope & Blast Radius")
        assert "PR Age" in md

    def test_review_signals_and_findings_appear_in_the_same_table(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps(self._scope()))
        (tmp_path / "pr_signals.json").write_text(json.dumps({"tracker": "github", "prs": {"42": {
            "groups": ["comments", "reviewers", "tasks", "commits"], "truncated": [], "error": "",
            "comments_human": 4, "comments_bot": 2, "major_comments_human": 1, "major_comments_bot": 0,
            "reviewers": [], "reviewers_human": 2, "reviewers_bot": 1, "approvers": ["bob"],
            "tasks_human": 3, "tasks_bot": 1, "tasks_unresolved": 2, "commits": 6}}}))
        (tmp_path / "findings.json").write_text(json.dumps({"findings": [{"severity": "P1"}, {"severity": "P2"}, {"severity": "P3"}]}))
        md, _ = _build_report(tmp_path, "42", "PR risk")
        assert md.count("| Metric | Value | Benchmark |") == 1
        assert "| Comments (human · bot) | 4 👤 · 2 🤖 |" in md
        assert "| Tasks (human · bot) | 3 👤 · 1 🤖 (2 open) |" in md
        assert "| Commits | 6 |" in md
        assert "| Major/Critical Issues | 2 (ai 1 · human 1) |" in md
        assert "| Reviewers | 1/2 ✅ · 1 🤖 |" in md

    def test_failed_signal_fetch_is_not_zero(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps(self._scope()))
        (tmp_path / "pr_signals.json").write_text(json.dumps({"tracker": "github", "prs": {"42": {"error": "rate limit", "groups": []}}}))
        md, _ = _build_report(tmp_path, "42", "PR risk")
        assert "| Comments (human · bot) | n/a |" in md

    def test_dashboard_absent_without_pr_number(self, tmp_path):
        # Aggregate mode (no PR number) → no single-PR metrics dashboard
        (tmp_path / "scope.json").write_text(json.dumps(self._scope()))
        md, _ = _build_report(tmp_path, "", "Merge Queue")
        assert "LOC Changed" not in md


class TestBuildMqSlackSummary:
    @staticmethod
    def _make_prs(n_feature=10, n_bug=3, n_test=2) -> list[dict]:
        prs = []
        for _ in range(n_feature):
            prs.append({"pr_type": "feature", "created_at": "2026-09-15",
                        "blast_radius": "low", "ci_status": "pass", "category": "ui"})
        for _ in range(n_bug):
            prs.append({"pr_type": "bug", "created_at": "2026-08-01",
                        "blast_radius": "high", "ci_status": "pass", "category": "api"})
        for _ in range(n_test):
            prs.append({"pr_type": "test", "created_at": "2026-09-10",
                        "blast_radius": "low", "ci_status": "fail", "category": "test"})
        return prs

    def test_includes_deploy_risk(self):
        prs = self._make_prs(n_feature=80, n_bug=15, n_test=5)
        lanes = [{"prs": prs[:50]}, {"prs": prs[50:]}]
        ctx = {"MQ_TOTAL": str(len(prs)), "MQ_HIGH_RISK": "15", "MQ_NEEDS_REVIEW": "10"}
        text = _build_mq_slack_summary(ctx, prs, lanes)
        assert "Deploy Risk" in text
        assert "Defect rate" in text
        assert "Batch success" in text

    def test_includes_categories(self):
        prs = self._make_prs()
        lanes = [{"prs": prs}]
        ctx = {"MQ_TOTAL": str(len(prs)), "MQ_HIGH_RISK": "3", "MQ_NEEDS_REVIEW": "0"}
        text = _build_mq_slack_summary(ctx, prs, lanes)
        assert "Categories" in text
        assert "ui" in text

    def test_includes_throughput(self):
        prs = self._make_prs()
        lanes = [{"prs": prs}]
        ctx = {"MQ_TOTAL": str(len(prs)), "MQ_HIGH_RISK": "3", "MQ_NEEDS_REVIEW": "0"}
        text = _build_mq_slack_summary(ctx, prs, lanes)
        assert "Throughput" in text
        assert "avg age" in text
        assert "queued post-release defect fixes" in text

    def test_no_deploy_risk_when_zero_defects(self):
        prs = self._make_prs(n_feature=20, n_bug=0, n_test=5)
        lanes = [{"prs": prs}]
        ctx = {"MQ_TOTAL": str(len(prs)), "MQ_HIGH_RISK": "0", "MQ_NEEDS_REVIEW": "0"}
        text = _build_mq_slack_summary(ctx, prs, lanes)
        assert "Defect rate: 0.0%" in text
        assert "Batch success" not in text


class TestCorruptSignalsFile:
    @pytest.mark.parametrize("content", ["[]", "null", "42", "{\"prs\": []}", "{\"prs\": {\"42\": []}}", "{not json"])
    def test_report_renders_without_signals(self, tmp_path, content):
        (tmp_path / "scope.json").write_text(json.dumps({"scope": "api", "blast_radius": "low", "changed_files": 1, "additions": 1, "deletions": 0}))
        (tmp_path / "pr_signals.json").write_text(content)
        md, _ = _build_report(tmp_path, "42", "PR risk")
        assert "| Comments (human · bot) | — |" in md

    def test_a_record_missing_its_counts_does_not_crash(self, tmp_path):
        (tmp_path / "scope.json").write_text(json.dumps({"scope": "api", "blast_radius": "low", "changed_files": 1, "additions": 1, "deletions": 0}))
        (tmp_path / "pr_signals.json").write_text(json.dumps({"prs": {"42": {"groups": ["comments", "tasks", "commits"]}}}))
        md, _ = _build_report(tmp_path, "42", "PR risk")
        assert "| Comments (human · bot) | 0 👤 · 0 🤖 |" in md
