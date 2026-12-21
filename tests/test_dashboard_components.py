"""Tests for scripts/common/dashboard: pure HTML components and the shared theme.

Expected strings come from the dashboard rules (docs/pr-metrics.md): unavailable is
"—", never 0; every dynamic value is HTML-escaped; the report CSP forbids scripts.
"""

import re
from datetime import date

import pytest

from scripts.common.dashboard import components as c
from scripts.common.dashboard import theme

TODAY = date(2026, 12, 21)


class TestCountdown:
    def test_days_left(self):
        assert "30d left" in c.countdown(date(2027, 1, 20), TODAY)

    def test_due_today(self):
        assert "due today" in c.countdown(TODAY, TODAY)

    def test_overdue_is_flagged(self):
        html = c.countdown(date(2026, 11, 9), TODAY)
        assert "42d overdue" in html
        assert "overdue" in html.split('class="')[1].split('"')[0]

    def test_near_deadline_class(self):
        assert "soon" in c.countdown(date(2026, 12, 25), TODAY).split('class="')[1].split('"')[0]

    def test_unknown_due_date_is_dash_not_zero(self):
        assert c.countdown(None, TODAY) == '<span class="muted">—</span>'

    def test_accepts_iso_string(self):
        assert "30d left" in c.countdown("2027-01-20", TODAY)

    def test_malformed_date_is_dash(self):
        assert "—" in c.countdown("not-a-date", TODAY)


class TestPill:
    def test_escapes_text(self):
        assert "&lt;script&gt;" in c.pill("p1", "<script>")
        assert "<script>" not in c.pill("p1", "<script>")

    def test_unknown_kind_falls_back_to_neutral(self):
        assert "pill-neutral" in c.pill("nope", "x")


class TestStageTracker:
    STAGES = ["Planned", "In progress", "PR open", "In review", "Merged"]

    def test_marks_done_current_and_todo(self):
        html = c.stage_tracker([{"key": "A-1", "title": "t", "stage": "PR open"}], self.STAGES)
        assert html.count("stage-done") == 2
        assert html.count("stage-current") == 1
        assert html.count("stage-todo") == 2

    def test_last_stage_is_all_done(self):
        html = c.stage_tracker([{"key": "A-1", "title": "t", "stage": "Merged"}], self.STAGES)
        assert html.count("stage-done") == 5
        assert "stage-current" not in html

    def test_unknown_stage_renders_dash_and_no_dots(self):
        html = c.stage_tracker([{"key": "A-1", "title": "t", "stage": None}], self.STAGES)
        assert "stage-done" not in html and "stage-current" not in html
        assert "—" in html and 'colspan="5"' in html

    def test_one_header_column_per_stage_and_no_nested_headers(self):
        html = c.stage_tracker([{"key": "A-1", "title": "t", "stage": "Planned"}], self.STAGES)
        assert len(re.findall(r"<th[ >]", html)) == 2 + 5 and "<th><th" not in html

    def test_blocked_overlay(self):
        html = c.stage_tracker([{"key": "A-1", "title": "t", "stage": "In progress", "blocked": True}], self.STAGES)
        assert "blocked" in html

    def test_key_links_when_url_given_and_title_is_escaped(self):
        html = c.stage_tracker([{"key": "A-1", "title": "a<b", "stage": "Planned", "url": "https://x.test/A-1"}], self.STAGES)
        assert 'href="https://x.test/A-1"' in html
        assert "a&lt;b" in html

    def test_rejects_non_http_urls(self):
        html = c.stage_tracker([{"key": "A-1", "title": "t", "stage": "Planned", "url": "javascript:alert(1)"}], self.STAGES)
        assert "javascript:" not in html


class TestCiDots:
    @pytest.mark.parametrize("ci,expect", [("pass", "dot-ok"), ("fail", "dot-bad"), ("pending", "dot-run"), ("unknown", "dot-unknown"), (None, "dot-unknown")])
    def test_ci_state(self, ci, expect):
        assert expect in c.ci_dots({"ci": ci, "approvals": 0})

    def test_approvals_shown_as_count(self):
        assert "2 approvals" in c.ci_dots({"ci": "pass", "approvals": 2})

    def test_one_approval_is_singular(self):
        assert "1 approval<" in c.ci_dots({"ci": "pass", "approvals": 1}) and "0 approvals" in c.ci_dots({"ci": "pass", "approvals": 0})

    def test_unknown_approvals_is_dash(self):
        assert "— approvals" in c.ci_dots({"ci": "pass", "approvals": None})


class TestStatTiles:
    def test_none_value_is_dash_zero_is_zero(self):
        html = c.stat_tiles([("Open", 0), ("Blocked", None)])
        assert ">0<" in html and ">—<" in html


class TestHeatgrid:
    def test_unknown_cell_is_dash_and_zero_is_zero(self):
        html = c.heatgrid(["Mon", "Tue"], [("Approvals", [0, None])])
        assert ">0<" in html and ">—<" in html

    def test_intensity_scales_with_value(self):
        html = c.heatgrid(["Mon", "Tue"], [("PRs", [1, 4])])
        assert "heat-1" in html and "heat-4" in html or "heat-3" in html


class TestFeed:
    def test_tone_and_escape(self):
        html = c.feed([{"when": "1m", "who": "bot", "text": "<b>x</b>", "tone": "warning"}])
        assert "tone-warning" in html and "&lt;b&gt;" in html

    def test_empty_feed_says_so(self):
        assert "No activity" in c.feed([])


class TestCard:
    def test_empty_body_renders_note_not_blank(self):
        assert "No data" in c.card("Needs review", "")


class TestTheme:
    def test_no_scripts_allowed_by_report_csp(self):
        page = theme.page("T", "<p>x</p>")
        assert "<script" not in page

    def test_supports_light_and_dark(self):
        assert "prefers-color-scheme: dark" in theme.CSS

    def test_page_escapes_title(self):
        assert "&lt;i&gt;" in theme.page("<i>", "")


class TestLinkAndTable:
    def test_link_with_title_hover(self):
        assert c.link("#12", "https://x.test/12", "Fix <it>") == '<a href="https://x.test/12" title="Fix &lt;it&gt;">#12</a>'

    def test_link_drops_unsafe_url_but_keeps_label(self):
        assert c.link("x", "javascript:alert(1)") == "x"

    def test_link_without_url_is_escaped_label(self):
        assert c.link("<b>", "") == "&lt;b&gt;"

    def test_table_headers_escaped_cells_are_trusted_html(self):
        html = c.table(["A<b>", "Days"], [["<i>x</i>", "3"]], numeric=[1])
        assert "A&lt;b&gt;" in html and "<i>x</i>" in html
        assert "<th class='num'>Days</th>" in html and "<td class='num'>3</td>" in html

    def test_empty_table_is_a_note(self):
        assert "No rows" in c.table(["A"], [])


class TestDocument:
    def test_wraps_body_without_adding_a_heading(self):
        doc = theme.document("T", "<h2>x</h2>")
        assert doc.startswith("<!DOCTYPE html>") and "<title>T</title>" in doc and "<h1>" not in doc and "<main><h2>x</h2></main>" in doc

    def test_page_is_document_plus_title_and_subtitle(self):
        page = theme.page("T", "<p>x</p>", "sub")
        assert "<h1>T</h1><div class=\"sub\">sub</div><p>x</p>" in page

    def test_markdown_elements_are_styled(self):
        for selector in ("pre", "code", "ul", "hr", "img", "h2", "blockquote"):
            assert selector in theme.CSS
