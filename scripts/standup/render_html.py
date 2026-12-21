"""Render standup signals + brief into a formatted HTML report.

Usage:
    python -m scripts.standup.render_html

Reads:  /workspace/signals.json
        /workspace/risk_report.md     (optional, Markdown)
Writes: /workspace/reports/report.html

Exit codes: 0=done, 1=error
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, timezone
from html import escape
from pathlib import Path

from scripts.common import scope, sprint_load
from scripts.common.config import load_config, get_workspace_dir
from scripts.common.dashboard import components as ui
from scripts.common.dashboard import theme
from scripts.common.progress import activity, deadlines, insights, stages
from scripts.common.report_utils import write_report
from scripts.common.slack_emoji import convert_slack_emoji
from scripts.common.slack_format import strip_section_heading
from scripts.standup import points


# ---------------------------------------------------------------------------
# Markdown → simple HTML (enough for risk_report)
# ---------------------------------------------------------------------------

def _md_to_html(text: str) -> str:
    """Convert the subset of Markdown/mrkdwn used in standup reports to HTML."""
    lines = text.splitlines()
    out: list[str] = []
    in_table = False
    list_tag = ""  # "ul" or "ol" — tracks which list is open
    in_code = False

    def _close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = ""

    for line in lines:
        # Code fences
        if line.strip().startswith("```"):
            if in_code:
                out.append("</pre></code>")
                in_code = False
            else:
                _close_list()
                out.append("<code><pre>")
                in_code = True
            continue
        if in_code:
            out.append(_esc(line))
            continue

        # Table rows
        if line.strip().startswith("|"):
            _close_list()
            if not in_table:
                out.append('<table class="table table-sm table-bordered">')
                in_table = True
            cols = [c.strip() for c in line.strip().strip("|").split("|")]
            if all(re.match(r"^[-: ]+$", c) for c in cols):
                continue  # separator row
            tag = "th" if not any("<td>" in r for r in out[-3:]) else "td"
            row_html = "".join(f"<{tag}>{_inline_md(_esc(c))}</{tag}>" for c in cols)
            out.append(f"<tr>{row_html}</tr>")
            continue
        else:
            if in_table:
                out.append("</table>")
                in_table = False

        # Headings
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        if m:
            _close_list()
            level = min(len(m.group(1)) + 2, 6)
            out.append(f"<h{level}>{_inline_md(_esc(m.group(2)))}</h{level}>")
            continue

        # HR
        if re.match(r"^---+$", line.strip()):
            _close_list()
            out.append("<hr>")
            continue

        # Unordered bullet
        if re.match(r"^[-*]\s+", line):
            if list_tag != "ul":
                _close_list()
                out.append("<ul>")
                list_tag = "ul"
            out.append(f"<li>{_inline_md(_esc(line[2:].strip()))}</li>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", line):
            if list_tag != "ol":
                _close_list()
                out.append("<ol>")
                list_tag = "ol"
            out.append(f"<li>{_inline_md(_esc(re.sub(r'^\d+\.\s+', '', line)))}</li>")
            continue

        # Close list on blank or non-list line
        if line.strip() == "":
            _close_list()
            out.append("")
        else:
            _close_list()
            out.append(f"<p>{_inline_md(_esc(line))}</p>")

    if in_table:
        out.append("</table>")
    _close_list()
    if in_code:
        out.append("</pre></code>")

    return "\n".join(out)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _inline_md(s: str) -> str:
    """Apply inline Markdown/mrkdwn: bold, italic, code, links, emoji shortcuts.

    Input has already been HTML-escaped by _esc(), so < > & are entities.
    Slack mrkdwn links <url|text> arrive as &lt;url|text&gt; — convert those first.
    Slack shortcodes (:rocket:, :spiral_calendar_pad:, etc.) are converted to Unicode.
    """
    s = convert_slack_emoji(s)
    # Slack mrkdwn links: &lt;https://...url|display text&gt; → <a href="url">text</a>
    s = re.sub(r"&lt;(https?://[^|&]+)\|([^&]+)&gt;", r'<a href="\1">\2</a>', s)
    # Bold **text** or *text* (mrkdwn)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"\*(.+?)\*", r"<strong>\1</strong>", s)
    # Italic _text_
    s = re.sub(r"_(.+?)_", r"<em>\1</em>", s)
    # Inline code
    s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    # Markdown links [text](url)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', s)
    return s


# ---------------------------------------------------------------------------
# Dashboard cards
# ---------------------------------------------------------------------------

WAITING_HOURS = 48


def _age(hours: float | None) -> str:
    """``60`` -> ``2d 12h``; unknown -> "—"."""
    if hours is None:
        return ui.DASH
    days, rest = divmod(int(hours), 24)
    return f"{days}d {rest}h" if days else f"{rest}h"


def _tiles(signals: dict) -> str:
    issues = [*signals.get("issues", []), *signals.get("done_issues", [])]
    open_issues = [i for i in issues if i.get("lane") != "done"]
    prs = signals.get("open_prs", [])
    return ui.stat_tiles([
        ("Open tickets", len(open_issues)),
        ("Blocked", sum(bool(i.get("is_blocked")) for i in open_issues)),
        ("Silent", sum(bool(i.get("is_stale")) for i in open_issues)),
        ("Open PRs", len(prs)),
        ("PRs waiting over 2d", sum((p.get("age_hours") or 0) > WAITING_HOURS for p in prs)),
    ])


def board_table(signals: dict) -> str:
    """Sprint card: points and issue count per lane (pending / in progress / review / done), total and days left."""
    lanes = [sprint_load.LANE_LABELS[lane].capitalize() for lane in sprint_load.LANES]
    rows = [[escape(r["board"]), escape(r["sprint"]), *(escape(c) for c in r["cells"].values()), f"<b>{escape(r['total'])}</b>",
             ui.DASH if r["days_left"] == "?" else escape(r["days_left"])] for r in points.board_rows(signals, date.today())]
    return ui.card("Board status", ui.table(["Board", "Sprint", *lanes, "Total", "Days left"], rows, numeric=range(2, 4 + len(lanes))) if rows else "")


def people_table(signals: dict) -> str:
    """Points-by-person card (busiest first); empty when nobody has issues."""
    rows = [[escape(r["person"]), *(escape(c) for c in r["cells"].values()), f"<b>{escape(r['total'])}</b>"] for r in points.people_rows(signals)]
    if not rows:
        return ""
    lanes = [sprint_load.LANE_LABELS[lane].capitalize() for lane in sprint_load.LANES]
    note = points.unpointed_note(signals)
    note_html = f"<p class='muted'>{escape(note)}</p>" if note else ""
    return ui.card("Points by person", ui.table(["Person", *lanes, "Total"], rows, numeric=range(1, 2 + len(lanes))) + note_html)


def _tracker_card(signals: dict) -> str:
    issues = [*signals.get("issues", []), *signals.get("done_issues", [])]
    rows = stages.tracker_rows(issues, signals.get("open_prs", []))
    return ui.card("Progress by ticket", ui.stage_tracker(rows, stages.STAGES) if rows else "", "stage from status and linked PRs")


def _needs_review_card(signals: dict) -> str:
    rows = [[ui.link(f"#{r['id']}", r["url"], r["title"]), escape(r["author"]), _age(r["age_hours"]),
             escape(", ".join(r["waiting_on"])) if r["waiting_on"] else ui.pill("warn", "no reviewer"), ui.ci_dots(r)]
            for r in stages.needs_review_rows(signals.get("open_prs", []))]
    body = ui.table(["PR", "Author", "Waiting", "Waiting on", "CI · approvals"], rows) if rows else ""
    return ui.card("Needs review", body, "longest waiting first")


def _team(signals: dict) -> set[str] | None:
    """The people the report is about (sprint assignees, or just the requester for ``--me``); None means everyone."""
    return set(signals["team_members"]) if signals.get("team_members") else None


def _deadlines_card(signals: dict, label_spec: str | None) -> str:
    issues = [*signals.get("issues", []), *signals.get("done_issues", [])]
    today = date.today()
    rows = [[ui.link(r["key"], r["url"], r["title"]), escape(r["title"]), ui.pill(*r["pill"]) if r["pill"] else "", ui.countdown(r["due"], today)]
            for r in deadlines.rows(issues, today, deadlines.parse_labels(label_spec))]
    return ui.card("Deadlines", ui.table(["Ticket", "Title", "", "Due"], rows) if rows else "", "open tickets with a due date")


def _insights_card(signals: dict) -> str:
    data = signals.get("insights")
    if not data:     # switched off (INSIGHTS=off) or not gathered: say nothing rather than show a grid of dashes
        return ""
    grid = insights.grid(data.get("events", []), date.today(), data.get("available", []), _team(signals))
    note = "<p class='muted'>Partial: only the most recently updated PRs and bugs were read.</p>" if data.get("truncated") else ""
    return ui.card("Insights", ui.heatgrid(grid["columns"], grid["rows"]) + note, "this week")


def _activity_card(signals: dict) -> str:
    team = _team(signals)
    events = [e for e in (signals.get("insights") or {}).get("events", []) if team is None or e.get("who") in team]
    comments = [{"key": i["key"], **c} for i in signals.get("issues", []) for c in i.get("recent_comments", [])]
    return ui.card("Activity", ui.feed(activity.feed(events, comments, datetime.now(timezone.utc))), "newest first")


def _brief_card(brief_md: str) -> str:
    return ui.card("Standup brief", f'<div class="brief-section">\n{_md_to_html(brief_md)}\n</div>') if brief_md else ""


def _risk_card(risk_md: str) -> str:
    return ui.card("Risk Report", _md_to_html(risk_md)) if risk_md else ""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _read_section(path: Path) -> str:
    return strip_section_heading(path.read_text().strip()) if path.exists() else ""


def main() -> None:
    config = load_config(required=[])
    workspace_dir = get_workspace_dir(config)

    signals_path = workspace_dir / "signals.json"
    if not signals_path.exists():
        print("ERROR: signals.json not found — run gather step first", file=sys.stderr)
        sys.exit(1)

    signals = json.loads(signals_path.read_text())
    brief_md = _read_section(workspace_dir / "standup_brief.md")
    if brief_md:
        print(f"[render_html] included standup_brief.md ({len(brief_md)} chars)", flush=True)

    today = date.today().isoformat()
    body = "".join([
        _tiles(signals), board_table(signals), _tracker_card(signals), _needs_review_card(signals),
        _deadlines_card(signals, config.get("DEADLINE_LABELS")), _insights_card(signals), _activity_card(signals), people_table(signals),
        _brief_card(brief_md), _risk_card(_read_section(workspace_dir / "risk_report.md")),
    ])
    generated = f"Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
    html = theme.page(f"Standup Report — {today}", body, " · ".join(filter(None, [scope.describe(signals), generated])))

    reports_dir = workspace_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = reports_dir / "report.html"
    write_report(out_path, html)
    print(f"[render_html] written: {out_path}", flush=True)
    sys.exit(0)


if __name__ == "__main__":
    from scripts.common.entrypoint import run_main
    run_main(main, "render_html_result.json")
