"""Tests for scripts/common/pr_classify.py — shared PR classification module.

Covers the public API that all three pipelines (MQ, PR-queue, PR-audit) rely on.
Exercises both BB-style and GH-style PR dicts to verify tracker-agnostic behavior.
"""
import pytest

from scripts.common.pr_metrics import PR_TYPE_EMOJI, RISK_EMOJI
from scripts.common.pr_classify import (
    SENSITIVE_PATHS,
    HIGH_BLAST_CATEGORIES,
    apply_blast_cap,
    build_category_breakdown,
    build_metrics_dashboard,
    build_open_pr_dashboard,
    build_pr_metrics_table,
    build_stale_pr_table,
    build_work_type_distribution,
    classify_pr_category,
    classify_pr_flags,
    classify_pr_type,
    compute_complexity,
    compute_is_hotspot,
    compute_risk_score,
    enrich_pr_with_metrics,
    extract_issue_ref,
    format_pr_status,
    is_test_file,
)


# ---------------------------------------------------------------------------
# Fixtures — canonical BB and GH PR dicts
# ---------------------------------------------------------------------------

def _bb_pr(**overrides):
    """Minimal Bitbucket-style PR dict."""
    pr = {
        "id": 42,
        "title": "feat: add payment gateway",
        "description": "Implements Stripe integration",
        "branch": "feature/payments",
        "source_branch": "feature/payments",
        "labels": [],
        "url": "https://bitbucket.org/acme/app/pull-requests/42",
        "blast_radius": "low",
    }
    pr.update(overrides)
    return pr


def _gh_pr(**overrides):
    """Minimal GitHub-style PR dict."""
    pr = {
        "number": 99,
        "title": "fix: null pointer in auth handler",
        "body": "Closes #55",
        "headRefName": "fix/auth-npe",
        "head_ref": "fix/auth-npe",
        "labels": [{"name": "bug"}],
        "url": "https://github.com/acme/app/pull/99",
        "blast_radius": "low",
    }
    pr.update(overrides)
    return pr


def _files(*specs):
    """Build file list from (path, additions, deletions) tuples."""
    return [{"path": p, "additions": a, "deletions": d} for p, a, d in specs]


# ---------------------------------------------------------------------------
# classify_pr_type — both schemas
# ---------------------------------------------------------------------------

class TestClassifyPrType:
    def test_security_keyword_wins(self):
        pr = _bb_pr(title="fix: patch CVE-2024-1234 vulnerability")
        assert classify_pr_type(pr) == "security"

    def test_label_bug(self):
        pr = _gh_pr(title="update login form", labels=[{"name": "bug"}])
        assert classify_pr_type(pr) == "bug"

    def test_conventional_commit(self):
        pr = _bb_pr(title="refactor(billing): extract payment module")
        assert classify_pr_type(pr) == "refactor"

    def test_title_keyword_feature(self):
        pr = _bb_pr(title="implement new dashboard widget")
        assert classify_pr_type(pr) == "feature"

    def test_branch_fallback_bug(self):
        pr = _gh_pr(title="some changes", labels=[], headRefName="bugfix/login-crash", head_ref="bugfix/login-crash")
        assert classify_pr_type(pr) == "bug"

    def test_bb_source_branch_used(self):
        pr = _bb_pr(title="some changes", branch="", source_branch="fix/payment-issue")
        assert classify_pr_type(pr) == "bug"

    def test_feature_fallback_when_no_signal(self):
        # No keywords → defaults to "feature" (most generic type) rather than "unknown"
        pr = {"title": "hello world", "branch": "", "description": "", "labels": []}
        assert classify_pr_type(pr) == "feature"

    def test_flags_test_pr(self):
        pr = _bb_pr(title="some code changes")
        flags = {"is_test_pr": True, "is_docs_pr": False, "is_wip_pr": False}
        assert classify_pr_type(pr, flags=flags) == "test"

    def test_flags_docs_pr(self):
        pr = _bb_pr(title="some code changes")
        flags = {"is_test_pr": False, "is_docs_pr": True, "is_wip_pr": False}
        assert classify_pr_type(pr, flags=flags) == "docs"

    def test_jira_summary_used_when_title_is_bare_key(self):
        # BB PRs from gather_pr_queue store Jira key as title; jira_summary has the real text
        pr = {"title": "PROJ-875", "jira_summary": "[Flaky Test] fix test instability in auth"}
        assert classify_pr_type(pr) == "test"

    def test_flaky_test_title_is_test_not_bug(self):
        # "flaky" matches _BUG_KEYWORDS but "test" in title should take priority
        pr = {"title": "[Flaky Test] fix test runner race condition"}
        assert classify_pr_type(pr) == "test"

    def test_label_test_overrides_bug_keywords(self):
        pr = {"title": "fix flaky assertion", "labels": ["test"]}
        assert classify_pr_type(pr) == "test"

    def test_conventional_commit_unknown_prefix_defaults_to_feature(self):
        # Unrecognized conventional commit prefix → feature, not unknown
        pr = {"title": "wip: experiment with new auth approach"}
        # "wip" is not in CONVENTIONAL_TYPE_MAP; should not match conventional commit RE
        # but even if it did, fallback should be feature
        result = classify_pr_type(pr)
        assert result != "unknown"

    def test_ui_change_with_no_keywords_is_feature(self):
        pr = {"title": "Change the font color in the tags for the Limits panel"}
        assert classify_pr_type(pr) == "feature"


# ---------------------------------------------------------------------------
# classify_pr_category
# ---------------------------------------------------------------------------

class TestClassifyPrCategory:
    def test_file_path_confidence(self):
        pr = _bb_pr()
        files = _files(("src/auth/handler.go", 10, 5))
        cat, conf = classify_pr_category(pr, files=files)
        assert cat == "authn_authz"
        assert conf == "file_path"

    def test_label_confidence(self):
        pr = _gh_pr(labels=[{"name": "security"}])
        cat, conf = classify_pr_category(pr)
        assert cat == "security"
        assert conf == "label"

    def test_title_confidence(self):
        pr = _bb_pr(title="update database migration script")
        cat, conf = classify_pr_category(pr)
        assert cat == "data"
        assert conf == "title"

    def test_unknown_when_no_signal(self):
        pr = _bb_pr(title="misc changes", labels=[], description="")
        cat, conf = classify_pr_category(pr)
        assert cat == "unknown"
        assert conf == "unknown"

    def test_test_category_from_files(self):
        files = _files(("tests/test_auth.py", 50, 10), ("tests/test_billing.py", 30, 5))
        pr = _bb_pr()
        cat, conf = classify_pr_category(pr, files=files)
        assert cat == "test"
        assert conf == "file_path"


# ---------------------------------------------------------------------------
# classify_pr_flags
# ---------------------------------------------------------------------------

class TestClassifyPrFlags:
    def test_test_pr_from_files(self):
        files = _files(("tests/test_foo.py", 10, 0), ("tests/test_bar.py", 5, 0))
        flags = classify_pr_flags(_bb_pr(), files=files)
        assert flags["is_test_pr"] is True

    def test_docs_pr_from_files(self):
        files = _files(("docs/setup.md", 10, 0), ("README.md", 5, 0))
        flags = classify_pr_flags(_bb_pr(), files=files)
        assert flags["is_docs_pr"] is True

    def test_wip_title(self):
        flags = classify_pr_flags(_gh_pr(title="[WIP] new auth flow"))
        assert flags["is_wip_pr"] is True

    def test_branch_docs_prefix(self):
        flags = classify_pr_flags(_bb_pr(branch="docs/update-readme", source_branch="docs/update-readme"))
        assert flags["is_docs_pr"] is True

    def test_gh_headRefName_used(self):
        pr = _gh_pr(headRefName="test/e2e-suite", head_ref="test/e2e-suite")
        flags = classify_pr_flags(pr)
        assert flags["is_test_pr"] is True


# ---------------------------------------------------------------------------
# compute_risk_score
# ---------------------------------------------------------------------------

class TestComputeRiskScore:
    def test_small_pr_has_score(self):
        pr = _bb_pr(blast_radius="low", category="config")
        files = _files(("config/app.yaml", 5, 2))
        result = compute_risk_score(pr, files=files)
        assert result["risk_tier"] in ("low", "medium")
        assert result["risk_score"] > 0

    def test_high_risk_security_pr(self):
        pr = _bb_pr(title="fix: critical CVE vulnerability", blast_radius="high", category="security")
        files = _files(("src/auth/handler.go", 200, 50), ("src/crypto/keys.go", 100, 30))
        result = compute_risk_score(pr, files=files)
        assert result["risk_tier"] == "high"

    def test_no_files_neutral(self):
        pr = _bb_pr()
        result = compute_risk_score(pr)
        assert result["risk_tier"] in ("low", "medium")
        assert "risk_dimensions" in result

    def test_risk_dimensions_keys(self):
        pr = _gh_pr()
        result = compute_risk_score(pr, files=_files(("src/app.ts", 10, 5)))
        dims = result["risk_dimensions"]
        assert set(dims.keys()) == {"size", "file_count", "blast_radius", "sensitive_paths", "test_coverage", "historical"}


# ---------------------------------------------------------------------------
# apply_blast_cap
# ---------------------------------------------------------------------------

class TestApplyBlastCap:
    def test_test_pr_caps_to_low(self):
        assert apply_blast_cap("high", {"is_test_pr": True}) == "low"

    def test_docs_pr_caps_to_low(self):
        assert apply_blast_cap("medium", {"is_docs_pr": True}) == "low"

    def test_wip_caps_to_medium(self):
        assert apply_blast_cap("high", {"is_wip_pr": True}) == "medium"

    def test_no_cap_without_flags(self):
        assert apply_blast_cap("high", {"is_test_pr": False, "is_docs_pr": False, "is_wip_pr": False}) == "high"


# ---------------------------------------------------------------------------
# extract_issue_ref
# ---------------------------------------------------------------------------

class TestExtractIssueRef:
    def test_jira_key_from_title(self):
        pr = _bb_pr(title="PROJ-123 fix auth bug")
        ref = extract_issue_ref(pr)
        assert ref is not None
        assert ref["key"] == "PROJ-123"

    def test_gh_closes_from_body(self):
        pr = _gh_pr(title="fix auth", body="Closes #55")
        ref = extract_issue_ref(pr)
        assert ref is not None
        assert ref["key"] == "#55"

    def test_none_when_no_ref(self):
        pr = _bb_pr(title="misc changes", description="no issue")
        assert extract_issue_ref(pr) is None


# ---------------------------------------------------------------------------
# compute_complexity / compute_is_hotspot
# ---------------------------------------------------------------------------

class TestComputeComplexity:
    def test_low(self):
        assert compute_complexity(10, 2) == "low"

    def test_medium_boundary(self):
        assert compute_complexity(100, 6) == "medium"
        assert compute_complexity(50, 10) == "low"

    def test_high(self):
        assert compute_complexity(1000, 10) == "high"

    def test_zero(self):
        assert compute_complexity(0, 0) == "low"


class TestComputeIsHotspot:
    def test_hotspot_when_sensitive(self):
        assert compute_is_hotspot({"sensitive_paths": 3}) is True

    def test_not_hotspot_when_zero(self):
        assert compute_is_hotspot({"sensitive_paths": 0}) is False

    def test_not_hotspot_when_missing(self):
        assert compute_is_hotspot({}) is False


# ---------------------------------------------------------------------------
# enrich_pr_with_metrics — full enrichment
# ---------------------------------------------------------------------------

class TestEnrichPrWithMetrics:
    def test_bb_pr_with_files(self):
        pr = _bb_pr()
        files = _files(
            ("src/billing/charge.go", 100, 30),
            ("src/billing/refund.go", 50, 10),
            ("tests/test_charge.go", 20, 5),
        )
        enrich_pr_with_metrics(pr, files=files)
        assert pr["pr_type"] == "feature"
        assert pr["category"] in ("backend", "api", "test", "unknown")
        assert pr["blast_radius"] in ("low", "medium", "high")
        assert pr["risk_tier"] in ("low", "medium", "high")
        assert pr["total_loc"] == 215
        assert pr["file_count"] == 3
        assert pr["complexity"] in ("low", "medium", "high")
        assert isinstance(pr["is_hotspot"], bool)

    def test_gh_pr_without_files(self):
        pr = _gh_pr()
        enrich_pr_with_metrics(pr)
        assert pr["pr_type"] == "bug"
        assert pr["category"] is not None
        assert pr["risk_tier"] in ("low", "medium", "high")
        assert pr["total_loc"] == 0
        assert pr["file_count"] == 0
        assert pr["complexity"] == "low"

    def test_test_pr_category_override(self):
        pr = _bb_pr(title="[SDET] add auth tests")
        files = _files(("tests/test_auth.py", 100, 10), ("tests/test_billing.py", 50, 5))
        enrich_pr_with_metrics(pr, files=files)
        assert pr["is_test_pr"] is True
        assert pr["category"] == "test"
        assert pr["blast_radius"] == "low"

    def test_sensitive_path_hotspot(self):
        pr = _bb_pr(title="update auth handler")
        files = _files(("src/auth/handler.go", 50, 20))
        enrich_pr_with_metrics(pr, files=files)
        assert pr["is_hotspot"] is True

    def test_all_fields_present(self):
        pr = _bb_pr()
        enrich_pr_with_metrics(pr)
        required = [
            "pr_type", "category", "category_confidence", "blast_radius",
            "risk_score", "risk_tier", "risk_dimensions", "complexity",
            "is_hotspot", "total_loc", "file_count", "is_test_pr",
            "is_wip_pr", "is_docs_pr",
        ]
        for field in required:
            assert field in pr, f"Missing field: {field}"


# ---------------------------------------------------------------------------
# Summary table builders
# ---------------------------------------------------------------------------

class TestBuildCategoryBreakdown:
    def test_empty_prs(self):
        assert build_category_breakdown([]) == []

    def test_all_unknown(self):
        prs = [{"category": "unknown", "pr_type": "unknown"}] * 5
        assert build_category_breakdown(prs) == []

    def test_basic_table(self):
        prs = [
            {"category": "api", "pr_type": "feature", "blast_radius": "low"},
            {"category": "api", "pr_type": "bug", "blast_radius": "low"},
            {"category": "security", "pr_type": "security", "risk_tier": "high"},
        ]
        lines = build_category_breakdown(prs)
        table_text = "\n".join(lines)
        assert "### Category Breakdown" in table_text
        assert "| api |" in table_text
        assert "| security |" in table_text
        assert "| Category | PRs | Bug PRs | High-Blast | Hotspot |" in table_text

    def test_hotspot_from_bug_count(self):
        prs = [{"category": "api", "pr_type": "bug"} for _ in range(4)]
        lines = build_category_breakdown(prs)
        table_text = "\n".join(lines)
        assert "🔥" in table_text

    def test_lanes_hotspot(self):
        prs = [{"category": "sre", "pr_type": "chore"}]
        lanes = [{"hotspots": ["sre"]}]
        lines = build_category_breakdown(prs, lanes=lanes)
        table_text = "\n".join(lines)
        assert "🔥 yes" in table_text


class TestBuildWorkTypeDistribution:
    def test_empty_prs(self):
        assert build_work_type_distribution([]) == []

    def test_all_unknown_returns_empty(self):
        prs = [{"pr_type": "unknown"}] * 5
        lines = build_work_type_distribution(prs)
        assert lines == []

    def test_basic_table(self):
        prs = [
            {"pr_type": "feature"},
            {"pr_type": "feature"},
            {"pr_type": "bug"},
        ]
        lines = build_work_type_distribution(prs)
        table_text = "\n".join(lines)
        assert "### Work Type Distribution" in table_text
        assert "feature" in table_text
        assert "bug" in table_text
        assert "66.7%" in table_text

    def test_type_order(self):
        prs = [{"pr_type": "docs"}, {"pr_type": "feature"}]
        lines = build_work_type_distribution(prs)
        feature_idx = next(i for i, l in enumerate(lines) if "feature" in l)
        docs_idx = next(i for i, l in enumerate(lines) if "docs" in l)
        assert feature_idx < docs_idx


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------

class TestIsTestFile:
    def test_python_test(self):
        assert is_test_file("tests/test_auth.py") is True

    def test_go_test(self):
        assert is_test_file("pkg/handler_test.go") is True

    def test_js_test(self):
        assert is_test_file("src/app.test.ts") is True

    def test_regular_file(self):
        assert is_test_file("src/handler.go") is False


class TestSensitivePaths:
    def test_auth_path(self):
        assert SENSITIVE_PATHS.search("src/auth/handler.go") is not None

    def test_migration_path(self):
        assert SENSITIVE_PATHS.search("db/migrations/001.sql") is not None

    def test_safe_path(self):
        assert SENSITIVE_PATHS.search("src/utils/string.go") is None


# ---------------------------------------------------------------------------
# Display constants
# ---------------------------------------------------------------------------

class TestConstants:
    def test_all_pr_types_have_emoji(self):
        for t in ("bug", "feature", "refactor", "chore", "security", "test", "docs", "unknown"):
            assert t in PR_TYPE_EMOJI

    def test_all_risk_tiers_have_emoji(self):
        for t in ("high", "medium", "low"):
            assert t in RISK_EMOJI

    def test_high_blast_categories(self):
        assert "security" in HIGH_BLAST_CATEGORIES
        assert "authn_authz" in HIGH_BLAST_CATEGORIES


# ---------------------------------------------------------------------------
# Category classification — test-file over-matching fix
# ---------------------------------------------------------------------------

class TestCategoryTestFileFiltering:
    """Verify that PRs with mixed source+test files aren't blindly classified as 'test'."""

    def test_mixed_files_classifies_from_source(self):
        files = _files(
            ("src/api/routes.ts", 50, 10),
            ("src/__tests__/routes.test.ts", 30, 5),
        )
        pr = _bb_pr(title="reclassify action-verb routes")
        cat, conf = classify_pr_category(pr, files=files)
        assert cat != "test", "Should not classify as test when source files present"
        assert conf == "file_path"

    def test_all_test_files_classifies_as_test(self):
        files = _files(
            ("tests/test_auth.py", 50, 10),
            ("tests/test_billing.py", 30, 5),
        )
        pr = _bb_pr()
        cat, conf = classify_pr_category(pr, files=files)
        assert cat == "test"

    def test_majority_test_files_classifies_as_test(self):
        files = _files(
            ("tests/test_a.py", 10, 0),
            ("tests/test_b.py", 10, 0),
            ("tests/test_c.py", 10, 0),
            ("tests/test_d.py", 10, 0),
            ("src/utils.py", 5, 0),
        )
        pr = _bb_pr()
        cat, conf = classify_pr_category(pr, files=files)
        assert cat == "test"

    def test_backend_files_with_test_files(self):
        files = _files(
            ("src/worker/handler.go", 80, 20),
            ("src/worker/handler_test.go", 40, 10),
        )
        pr = _bb_pr(title="rolling upgrade workers")
        cat, conf = classify_pr_category(pr, files=files)
        assert cat != "test"


# ---------------------------------------------------------------------------
# New bug keyword patterns
# ---------------------------------------------------------------------------

class TestNewBugKeywords:
    def test_flaky_test_is_test_not_bug(self):
        # Test keywords win over flaky (bug keyword) — "[Flaky Test]" is a test PR
        assert classify_pr_type(_bb_pr(title="[Flaky Test] fix test input")) == "test"

    def test_should_not(self):
        assert classify_pr_type(_bb_pr(title="TLS settings should not be displayed")) == "bug"

    def test_can_drop(self):
        assert classify_pr_type(_bb_pr(title="LogSearch grid can drop results")) == "bug"

    def test_silently_skips(self):
        assert classify_pr_type(_bb_pr(title="Rolling upgrade silently skips workers")) == "bug"

    def test_not_upgrading(self):
        assert classify_pr_type(_bb_pr(title="Worker not upgrading through outpost")) == "bug"

    def test_investigate(self):
        assert classify_pr_type(_bb_pr(title="Investigate Socket disconnect issue")) == "bug"

    def test_reclassify_is_refactor(self):
        assert classify_pr_type(_bb_pr(title="v2: reclassify action-verb routes")) == "refactor"

    def test_description_fallback_bug(self):
        pr = {"title": "misc changes", "description": "This fixes a regression in auth",
              "branch": "", "labels": []}
        assert classify_pr_type(pr) == "bug"

    def test_description_fallback_feature(self):
        pr = {"title": "misc changes", "description": "Implements new dashboard widget",
              "branch": "", "labels": []}
        assert classify_pr_type(pr) == "feature"


# ---------------------------------------------------------------------------
# New category title patterns
# ---------------------------------------------------------------------------

class TestNewCategoryTitlePatterns:
    def test_backend_worker(self):
        cat, conf = classify_pr_category(_bb_pr(title="Rolling upgrade silently skips workers"))
        assert cat == "backend"
        assert conf == "title"

    def test_backend_socket(self):
        cat, conf = classify_pr_category(_bb_pr(title="Investigate Socket disconnect issue"))
        assert cat == "backend"
        assert conf == "title"

    def test_api_routes(self):
        cat, conf = classify_pr_category(_bb_pr(title="reclassify action-verb routes"))
        assert cat == "api"
        assert conf == "title"

    def test_security_tls(self):
        cat, conf = classify_pr_category(_bb_pr(title="TLS settings should not be displayed"))
        assert cat == "security"
        assert conf == "title"

    def test_ui_grid(self):
        cat, conf = classify_pr_category(_bb_pr(title="LogSearch grid can drop results"))
        assert cat == "ui"
        assert conf == "title"

    def test_ui_font(self):
        cat, conf = classify_pr_category(_bb_pr(title="Change the font color in the tags"))
        assert cat == "ui"
        assert conf == "title"


# ---------------------------------------------------------------------------
# build_pr_metrics_table
# ---------------------------------------------------------------------------

class TestBuildPrMetricsTable:
    def test_empty(self):
        assert build_pr_metrics_table([]) == []

    def test_basic_table(self):
        prs = [
            {"pr_number": 123, "author": "alice", "category": "api",
             "pr_type": "bug", "blast_radius": "low", "risk_score": 25.0,
             "risk_tier": "medium", "total_loc": 150, "file_count": 5,
             "complexity": "medium", "is_hotspot": True,
             "url": "https://github.com/org/repo/pull/123",
             "title": "Fix payment validation",
             "linked_issue": {"key": "PROJ-42", "url": "https://jira.example.com/browse/PROJ-42"}},
            {"pr_number": 456, "author": "bob", "category": "ui",
             "pr_type": "feature", "blast_radius": "low", "risk_score": 10.0,
             "risk_tier": "low", "total_loc": 30, "file_count": 2,
             "complexity": "low", "is_hotspot": False,
             "url": "https://github.com/org/repo/pull/456",
             "title": "Add dashboard widget"},
        ]
        lines = build_pr_metrics_table(prs)
        text = "\n".join(lines)
        assert "### Per-PR Metrics" in text
        assert "[#123]" in text
        assert "[#456]" in text
        assert "🔥" in text
        assert "[PROJ-42]" in text
        assert "Fix payment" in text

    def test_sorted_by_risk_descending(self):
        prs = [
            {"pr_number": 1, "risk_score": 5.0, "risk_tier": "low",
             "author": "a", "category": "ui", "pr_type": "bug",
             "blast_radius": "low", "total_loc": 10, "file_count": 1,
             "complexity": "low", "is_hotspot": False},
            {"pr_number": 2, "risk_score": 50.0, "risk_tier": "high",
             "author": "b", "category": "api", "pr_type": "bug",
             "blast_radius": "high", "total_loc": 500, "file_count": 20,
             "complexity": "high", "is_hotspot": True},
        ]
        lines = build_pr_metrics_table(prs)
        text = "\n".join(lines)
        idx_pr2 = text.index("| 1 |")
        idx_pr1 = text.index("| 2 |")
        assert idx_pr2 < idx_pr1, "Higher risk PR should appear first (row 1)"

    def test_all_column_headers_present(self):
        prs = [{"pr_number": 1, "author": "a", "category": "api",
                "pr_type": "bug", "blast_radius": "low", "risk_score": 10.0,
                "risk_tier": "low", "total_loc": 10, "file_count": 1,
                "complexity": "low", "is_hotspot": False}]
        lines = build_pr_metrics_table(prs)
        header = lines[2]
        for col in ["Status", "PR", "Category", "Type", "Blast", "Risk", "LOC", "Files", "CI", "Age", "Reviewers", "Issues"]:
            assert col in header, f"Missing column: {col}"
        assert "Hotspot" not in header, "Hotspot is shown as 🔥 prefix on Category, not a separate column"

    def test_missing_fields_graceful(self):
        prs = [{"pr_number": 99}]
        lines = build_pr_metrics_table(prs)
        text = "\n".join(lines)
        assert "#99" in text


# ---------------------------------------------------------------------------
# HTML emoji annotation
# ---------------------------------------------------------------------------

class TestAnnotateEmoji:
    def test_wraps_known_emoji_in_span(self):
        from scripts.common.report_renderer import _annotate_emoji
        result = _annotate_emoji("🔴 high risk")
        assert '<span title="High">🔴</span>' in result

    def test_preserves_unknown_emoji(self):
        from scripts.common.report_renderer import _annotate_emoji
        result = _annotate_emoji("👍 approved")
        assert "👍" in result
        assert "<span" not in result

    def test_render_simple_html_includes_hover_labels(self):
        from scripts.common.report_renderer import render_simple_html
        html = render_simple_html("Test", "| Risk |\n|------|\n| 🔴 high |")
        assert 'title="High"' in html
        assert "🔴" in html


# ---------------------------------------------------------------------------
# format_pr_status — status label derivation
# ---------------------------------------------------------------------------

class TestFormatPrStatus:
    def test_merged(self):
        pr = {"merged_at": "2026-01-01T00:00:00Z", "state": "merged"}
        assert format_pr_status(pr) == "🟣 MERGED"

    def test_merged_via_state_only(self):
        pr = {"state": "merged", "merged_at": None}
        assert format_pr_status(pr) == "🟣 MERGED"

    def test_declined(self):
        pr = {"state": "declined", "merged_at": None}
        assert format_pr_status(pr) == "🔴 DECLINED"

    def test_closed_without_merge_is_declined(self):
        pr = {"state": "closed", "merged_at": None}
        assert format_pr_status(pr) == "🔴 DECLINED"

    def test_wip(self):
        pr = {"state": "open", "is_wip_pr": True, "merged_at": None}
        assert format_pr_status(pr) == "🔵 WIP"

    def test_pending_no_substantive_review(self):
        pr = {"state": "open", "has_substantive_review": False, "merged_at": None}
        assert format_pr_status(pr) == "🟡 PENDING"

    def test_open_with_substantive_review(self):
        pr = {"state": "open", "has_substantive_review": True, "merged_at": None}
        assert format_pr_status(pr) == "🟢 OPEN"

    def test_empty_dict_defaults_to_pending(self):
        assert format_pr_status({}) == "🟡 PENDING"


# ---------------------------------------------------------------------------
# build_metrics_dashboard — portable metrics table
# ---------------------------------------------------------------------------

class TestBuildMetricsDashboard:
    def _pr(self, **kw):
        defaults = {
            "state": "open", "merged_at": None,
            "total_loc": 100, "additions": 60, "deletions": 40,
            "size_bucket": "s", "blast_radius": "low",
            "ci_status": "pass", "has_substantive_review": True,
            "is_bot_authored": False, "rubber_stamp_approvers": [],
            "approvers": ["alice"], "is_hotspot": False,
            "created_at": "2026-01-01T00:00:00Z",
        }
        defaults.update(kw)
        return defaults

    def test_empty_returns_empty_string(self):
        assert build_metrics_dashboard([]) == ""

    def test_returns_markdown_table(self):
        prs = [self._pr()]
        result = build_metrics_dashboard(prs)
        assert "### Metrics Dashboard" in result
        assert "| Metric | Value |" in result
        assert "PR State Breakdown" in result

    def test_standard_rows_present(self):
        prs = [self._pr(), self._pr(state="open", merged_at="2026-02-01T00:00:00Z")]
        result = build_metrics_dashboard(prs)
        for row in ["PR State Breakdown", "Avg PR Size", "Size Distribution",
                    "Blast Radius Distribution", "Review Coverage", "Stale PRs", "Hotspot Count", "Avg Age"]:
            assert row in result, f"Missing row: {row}"

    def test_ci_pass_rate_shown_when_known(self):
        prs = [self._pr(ci_status="pass"), self._pr(ci_status="fail")]
        result = build_metrics_dashboard(prs)
        assert "CI Pass Rate" in result
        assert "50.0%" in result

    def test_ci_pass_rate_na_when_all_unknown(self):
        prs = [self._pr(ci_status="unknown"), self._pr(ci_status="")]
        result = build_metrics_dashboard(prs)
        assert "N/A" in result

    def test_extra_rows_appended(self):
        prs = [self._pr()]
        extra = [("Queue Depth", "5", "≤20", "🟢", "Total PRs waiting")]
        result = build_metrics_dashboard(prs, extra_rows=extra)
        assert "Queue Depth" in result
        assert "Total PRs waiting" in result

    def test_merged_counted_correctly(self):
        prs = [
            self._pr(merged_at="2026-01-01T00:00:00Z"),
            self._pr(merged_at=None, state="open"),
            self._pr(merged_at=None, state="declined"),
        ]
        result = build_metrics_dashboard(prs)
        assert "merged=1" in result
        assert "declined=1" in result

    def test_dora_rows_present_with_merged_data(self):
        # 5 merged PRs spanning >0.5 weeks → DORA rows must appear
        prs = [
            self._pr(state="merged", merged_at="2026-09-01T10:00:00Z", created_at="2026-08-28T10:00:00Z"),
            self._pr(state="merged", merged_at="2026-09-05T10:00:00Z", created_at="2026-09-02T10:00:00Z"),
            self._pr(state="merged", merged_at="2026-09-10T10:00:00Z", created_at="2026-09-07T10:00:00Z"),
            self._pr(state="merged", merged_at="2026-09-15T10:00:00Z", created_at="2026-09-12T10:00:00Z"),
            self._pr(state="merged", merged_at="2026-09-20T10:00:00Z", created_at="2026-09-17T10:00:00Z"),
        ]
        result = build_metrics_dashboard(prs)
        assert "Deployment Frequency" in result
        assert "Lead Time (P50)" in result
        assert "PR Survival Rate" in result
        assert "Change Failure Rate" in result

    def test_dora_lead_time_row_has_correct_benchmark(self):
        prs = [
            self._pr(state="merged", merged_at="2026-09-01T10:00:00Z", created_at="2026-08-28T10:00:00Z"),
            self._pr(state="merged", merged_at="2026-09-05T10:00:00Z", created_at="2026-09-02T10:00:00Z"),
            self._pr(state="merged", merged_at="2026-09-10T10:00:00Z", created_at="2026-09-07T10:00:00Z"),
        ]
        result = build_metrics_dashboard(prs)
        assert "≤1d elite" in result

    def test_dora_rows_say_why_without_merged_data(self):
        # Open PRs have no merged_at: the four rows stay, as n/a with the reason, so every report has the same rows
        result = build_metrics_dashboard([self._pr(), self._pr(), self._pr()])
        for name in ("Deployment Frequency", "Change Failure Rate", "Lead Time (P50)", "PR Survival Rate"):
            assert f"| {name} | n/a |" in result
        assert "Needs 3+ merged PRs with dates in the report (0 here)" in result

    def test_defect_rate_and_feature_bug_ratio_come_from_every_batch(self):
        prs = [{**self._pr(), "pr_type": t} for t in ("bug", "feature", "feature", "feature", "security")]
        result = build_metrics_dashboard(prs)
        assert "| Defect Rate (proxy) | 40.0% (2/5) |" in result and "| Feature:Bug Ratio | 1.5:1 (3 feature / 2 bug) |" in result


# ---------------------------------------------------------------------------
# build_stale_pr_table — stale PR detection
# ---------------------------------------------------------------------------

class TestBuildStalePrTable:
    def _pr(self, age_hours=0, **kw):
        pr = {"pr_number": 1, "title": "some pr", "author": "alice",
              "risk_tier": "low", "state": "open", "merged_at": None,
              "age_hours": age_hours}
        pr.update(kw)
        return pr

    def test_empty_when_no_stale_prs(self):
        prs = [self._pr(age_hours=24)]  # 1 day — not stale
        result = build_stale_pr_table(prs, threshold_days=7)
        assert result == []

    def test_stale_prs_shown(self):
        prs = [self._pr(age_hours=8 * 24)]  # 8 days — stale
        lines = build_stale_pr_table(prs, threshold_days=7)
        text = "\n".join(lines)
        assert "Stale PRs" in text
        assert "8d" in text

    def test_sorted_oldest_first(self):
        prs = [
            self._pr(age_hours=10 * 24, pr_number=10),  # 10 days
            self._pr(age_hours=20 * 24, pr_number=20),  # 20 days
        ]
        lines = build_stale_pr_table(prs, threshold_days=7)
        text = "\n".join(lines)
        assert text.index("#20") < text.index("#10"), "Oldest PR should appear first"

    def test_custom_threshold(self):
        prs = [self._pr(age_hours=3 * 24)]  # 3 days
        assert build_stale_pr_table(prs, threshold_days=2) != []  # stale at 2d threshold
        assert build_stale_pr_table(prs, threshold_days=4) == []  # not stale at 4d threshold


# ---------------------------------------------------------------------------
# build_open_pr_dashboard — full open PR dashboard
# ---------------------------------------------------------------------------

class TestBuildOpenPrDashboard:
    def _enriched_pr(self, risk_tier="low", **kw):
        pr = {"pr_number": 1, "title": "test pr", "author": "alice",
              "state": "open", "merged_at": None,
              "risk_tier": risk_tier, "risk_score": 10.0,
              "blast_radius": "low", "category": "backend", "pr_type": "feature",
              "total_loc": 100, "file_count": 3, "is_hotspot": False,
              "ci_status": "pass", "has_substantive_review": True,
              "reviewer_count": 1, "linked_issue": None,
              "is_bot_authored": False, "rubber_stamp_approvers": [],
              "approvers": ["alice"], "age_hours": 0}
        pr.update(kw)
        return pr

    def test_no_prs_returns_placeholder(self):
        result = build_open_pr_dashboard([])
        assert "No open PRs" in result

    def test_groups_by_risk_tier(self):
        prs = [
            self._enriched_pr(risk_tier="high", pr_number=1),
            self._enriched_pr(risk_tier="medium", pr_number=2),
            self._enriched_pr(risk_tier="low", pr_number=3),
        ]
        result = build_open_pr_dashboard(prs)
        assert "High Risk" in result
        assert "Medium Risk" in result
        assert "Low Risk" in result
        assert result.index("High Risk") < result.index("Medium Risk") < result.index("Low Risk")

    def test_includes_metrics_dashboard(self):
        prs = [self._enriched_pr()]
        result = build_open_pr_dashboard(prs)
        assert "Metrics Dashboard" in result

    def test_high_risk_section_only_when_present(self):
        prs = [self._enriched_pr(risk_tier="low")]
        result = build_open_pr_dashboard(prs)
        assert "High Risk" not in result
        assert "Low Risk" in result


# ---------------------------------------------------------------------------
# New columns in build_pr_metrics_table — CI / Age / Reviewers / Issues
# ---------------------------------------------------------------------------

class TestPrMetricsTableNewColumns:
    def _pr(self, **kw):
        defaults = {
            "pr_number": 7, "title": "Add feature", "author": "carol",
            "category": "api", "pr_type": "feature",
            "blast_radius": "medium", "risk_score": 20.0, "risk_tier": "medium",
            "total_loc": 200, "file_count": 8, "is_hotspot": False,
            "url": "https://github.com/org/repo/pull/7",
        }
        defaults.update(kw)
        return defaults

    def test_ci_pass_emoji(self):
        lines = build_pr_metrics_table([self._pr(ci_status="pass")])
        text = "\n".join(lines)
        assert "✅" in text

    def test_ci_fail_emoji(self):
        lines = build_pr_metrics_table([self._pr(ci_status="fail")])
        text = "\n".join(lines)
        assert "❌" in text

    def test_ci_pending_emoji(self):
        lines = build_pr_metrics_table([self._pr(ci_status="pending")])
        text = "\n".join(lines)
        assert "⏳" in text

    def test_ci_unknown_dash(self):
        lines = build_pr_metrics_table([self._pr(ci_status="unknown")])
        text = "\n".join(lines)
        # "-" as fallback for unknown CI
        assert "-" in text

    def test_age_shown(self):
        lines = build_pr_metrics_table([self._pr(age_days=5)])
        text = "\n".join(lines)
        assert "5d" in text

    def test_age_computed_from_age_hours_fallback(self):
        lines = build_pr_metrics_table([self._pr(age_hours=48)])  # 2 days
        text = "\n".join(lines)
        assert "2d" in text

    def test_reviewer_count_shown(self):
        lines = build_pr_metrics_table([self._pr(reviewer_count=3)])
        text = "\n".join(lines)
        assert "3" in text

    def test_reviewer_count_from_list(self):
        lines = build_pr_metrics_table([self._pr(reviewers=["a", "b"])])
        text = "\n".join(lines)
        assert "2" in text

    def test_issue_cell_linked(self):
        linked = {"key": "PROJ-1234", "url": "https://jira.example.com/browse/PROJ-1234"}
        lines = build_pr_metrics_table([self._pr(linked_issue=linked)])
        text = "\n".join(lines)
        assert "PROJ-1234" in text

    def test_status_column_merged(self):
        pr = self._pr(merged_at="2026-01-15T12:00:00Z", state="merged")
        lines = build_pr_metrics_table([pr])
        text = "\n".join(lines)
        assert "MERGED" in text

    def test_status_column_pending(self):
        pr = self._pr(state="open", has_substantive_review=False, merged_at=None)
        lines = build_pr_metrics_table([pr])
        text = "\n".join(lines)
        assert "PENDING" in text


class TestReviewRowsNeedAnalysedComments:
    def _pr(self, **kw):
        return {"pr_number": 1, "state": "open", "pr_type": "feature", "total_loc": 10, "has_substantive_review": False,
                "approvers": ["bob"], "rubber_stamp_approvers": [], **kw}

    def _rows(self, prs):
        return {l.split("|")[1].strip(): l for l in build_metrics_dashboard(prs).splitlines() if l.startswith("| ")}

    def test_prs_whose_comments_were_never_analysed_are_n_a_not_a_red_zero(self):
        rows = self._rows([self._pr(), self._pr()])
        assert "| Review Coverage | n/a |" in rows["Review Coverage"] and "| Rubber-Stamp Rate | n/a |" in rows["Rubber-Stamp Rate"]

    def test_analysed_prs_count_and_the_rest_are_left_out(self):
        rows = self._rows([self._pr(review_depth_known=True, has_substantive_review=True), self._pr(review_depth_known=True), self._pr()])
        assert "| Review Coverage | 1/2 (50.0%) |" in rows["Review Coverage"]

    def test_review_signals_stand_in_for_the_comment_analysis(self):
        sig = {"groups": ["comments"], "comments_human": 3, "comments_bot": 0}
        quiet = {"groups": ["comments"], "comments_human": 0, "comments_bot": 2}
        rows = self._rows([self._pr(signals=sig), self._pr(signals=quiet)])
        assert "| Review Coverage | 1/2 (50.0%) |" in rows["Review Coverage"]


class TestDashboardRowsAreUniqueAndAboutOpenWork:
    def _pr(self, **kw):
        return {"pr_number": 1, "pr_type": "feature", "total_loc": 10, "created_at": "2020-01-01T00:00:00Z", **kw}

    def _names(self, text):
        return [l.split("|")[1].strip() for l in text.splitlines() if l.startswith("| ") and not l.startswith("| Metric")]

    def test_a_model_row_with_a_computed_name_does_not_duplicate_it_but_fills_an_na(self):
        prs = [self._pr(state="open", review_depth_known=True, has_substantive_review=True, approvers=["a"], rubber_stamp_approvers=["a"])]
        out = build_metrics_dashboard(prs, extra_rows=[("Stale PRs (>7d)", "99", "0", "🔴", "model"), ("Rubber-Stamp Rate", "5%", "≤10%", "🟢", "model"), ("Spec Coverage", "80%", "≥80%", "🟢", "m")])
        names = self._names(out)
        assert len(names) == len(set(names))
        assert "| Stale PRs (>7d) | 1/1 |" in out and "99" not in out        # computed wins
        out2 = build_metrics_dashboard([self._pr(state="open")], extra_rows=[("Rubber-Stamp Rate", "5.0%", "≤10%", "🟢", "model")])
        assert "| Rubber-Stamp Rate | 5.0% |" in out2 and "| Rubber-Stamp Rate | n/a |" not in out2   # computed was n/a: the model's value fills it

    def test_stale_and_avg_age_count_open_prs_only(self):
        prs = [self._pr(state="merged", merged_at="2020-01-02T00:00:00Z") for _ in range(4)] + [self._pr(state="open", created_at=None, age_hours=48)]
        out = build_metrics_dashboard(prs)
        assert "| Stale PRs (>7d) | 0/1 |" in out and "| Avg Age | 2d |" in out
        assert "| Stale PRs (>7d) | n/a |" in build_metrics_dashboard([self._pr(state="merged", merged_at="2020-01-02T00:00:00Z")])
        assert build_stale_pr_table(prs) == []


class TestBlastRadiusFromFiles:
    """Regression: the audit path never set blast_radius, so enrich_pr_with_metrics reported "low" for everything."""

    def _enrich(self, files, **pr):
        from scripts.common.pr_classify import enrich_pr_with_metrics
        p = {"title": "change", "labels": [], **pr}
        enrich_pr_with_metrics(p, files=[{"path": f, "additions": a, "deletions": d} for f, a, d in files])
        return p["blast_radius"]

    def test_sensitive_paths_are_high_whatever_the_size(self):
        assert self._enrich([("services/auth/token.py", 2, 1)]) == "high"

    def test_large_untested_change_across_modules_is_high(self):
        assert self._enrich([("a/x.py", 300, 200), ("b/y.py", 30, 0), ("c/z.py", 20, 0)]) == "high"

    def test_size_alone_is_not_high_and_spread_without_size_is_not_risk(self):
        assert self._enrich([("svc/a.py", 200, 150)]) == "medium"                                    # 350 source lines, one module, no tests
        assert self._enrich([("a/x.py", 1, 1), ("b/y.py", 1, 1), ("c/z.py", 1, 1)]) == "low"       # three modules, six lines

    def test_medium_and_low(self):
        assert self._enrich([("a/x.py", 80, 40), ("b/y.py", 30, 10)]) == "medium"                   # 160 lines in two modules, no tests
        assert self._enrich([("svc/a.py", 40, 30)]) == "low"
        assert self._enrich([("svc/a.py", 3, 1)]) == "low"

    def test_tests_docs_and_lock_files_do_not_count_toward_size(self):
        files = [("svc/a.py", 20, 5), ("svc/a_test.py", 400, 0), ("docs/guide.md", 300, 0), ("package-lock.json", 5000, 4000)]
        assert self._enrich(files) == "low"

    def test_an_explicit_value_set_by_the_caller_is_kept(self):
        assert self._enrich([("svc/a.py", 3, 1)], blast_radius="high") == "high"

    def test_docs_and_test_only_prs_stay_capped(self):
        assert self._enrich([("docs/auth/guide.md", 400, 10)], title="docs: update the auth guide") in ("low", "medium")

    def test_assess_blast_levels_and_reasons(self):
        from scripts.common.pr_classify import assess_blast
        big = [{"path": "a/x.py", "additions": 900, "deletions": 100}, {"path": "b/y.py", "additions": 100, "deletions": 50}]
        a = assess_blast(big)
        assert a["level"] == "high" and a["score"] == 6 and a["reasons"][0] == "1150 changed source lines"
        assert assess_blast(big + [{"path": "a/x_test.py", "additions": 5, "deletions": 0}])["score"] == 5       # tests changed: no "no tests" point
        assert assess_blast([{"path": "a/x.py", "additions": 2, "deletions": 1}], breaking=["medium"])["level"] == "high"
        assert assess_blast([{"path": "a/x.py", "additions": 2, "deletions": 1}], classes=["migration"])["reasons"] == ["database migration or schema change"]
        small = [{"path": "a/x.py", "additions": 2, "deletions": 1}]
        assert assess_blast(small, external=True, consumer_teams=2)["level"] == "medium"      # evidence, not an automatic high
        assert assess_blast(small, external=True)["level"] == "medium"
        assert assess_blast([{"path": "a/x.py", "additions": 2, "deletions": 1}], breaking=["low"])["level"] == "low"
        assert assess_blast([{"path": "docs/auth/a.md", "additions": 50, "deletions": 0}], areas=())["level"] == "low"

    def test_review_defect_priority_and_branch_evidence_raise_a_mid_sized_change(self):
        from scripts.common.pr_classify import assess_blast
        mid = [{"path": "a/x.py", "additions": 120, "deletions": 60}, {"path": "b/y.py", "additions": 40, "deletions": 0}]
        assert assess_blast(mid)["level"] == "medium"
        worse = assess_blast(mid, substantive_review=False, defect=True, priority="Highest", base_branch="release/4.1")
        assert worse["level"] == "high" and {"no substantive review", "revert or hotfix", "Highest priority", "targets release/4.1"} <= set(worse["reasons"])
