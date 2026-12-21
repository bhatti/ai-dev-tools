"""Shared HTML/Markdown report renderer for implement self-review artifacts."""
from __future__ import annotations

import re

from scripts.common.dashboard import theme
from scripts.common.dashboard.components import safe_url as _safe_url
from scripts.common.slack_emoji import convert_slack_emoji

_STATUS_EMOJI = {
    "DONE": "✅",
    "TESTS_FAILING": "🔴",
    "CANNOT_IMPLEMENT": "🚫",
    "PARTIAL": "🟡",
    "ERROR": "❌",
}


def render_implement_report_md(issue_id: str, result: dict) -> str:
    """Render implement self-review result as a Markdown report."""
    status = result.get("status", "UNKNOWN")
    summary = result.get("summary", "")
    files_changed = result.get("files_changed", [])
    commits = result.get("commits", 0)
    tests_status = result.get("tests_status", "")
    reason = result.get("reason", "")

    emoji = _STATUS_EMOJI.get(status, "❓")
    lines = [
        f"# {emoji} Implementation — {status}",
        "",
        f"**Issue:** {issue_id}",
        "",
    ]

    if summary:
        lines += ["## Summary", "", summary, ""]

    if reason:
        lines += ["## Details", "", reason, ""]

    if files_changed:
        lines += [f"## Changed Files ({len(files_changed)})", ""]
        for f in files_changed:
            lines.append(f"- `{f}`")
        lines.append("")

    meta = []
    if commits:
        meta.append(f"Commits: {commits}")
    if tests_status:
        meta.append(f"Tests: {tests_status}")
    if meta:
        lines += ["## Run Info", "", "  ".join(meta), ""]

    return "\n".join(l for l in lines if l is not None)


def render_implement_report_html(issue_id: str, result: dict, md_text: str) -> str:
    """Wrap the implement Markdown report in HTML for browser viewing."""
    status = result.get("status", "UNKNOWN")
    title = f"Implementation {issue_id} — {status}"
    return render_simple_html(title, md_text)


_EMOJI_LABELS: dict[str, str] = {
    "🔴": "High",
    "🟡": "Medium",
    "🟢": "Low / Healthy",
    "🐛": "Bug fix",
    "✨": "Feature",
    "♻️": "Refactor",
    "🔧": "Chore",
    "🔒": "Security",
    "🧪": "Test",
    "📝": "Documentation",
    "❓": "Unknown type",
    "🔥": "Hotspot",
    "⚠️": "Warning",
    "🔵": "Current position",
    "░": "Gauge empty",
}

_EMOJI_RE = re.compile("|".join(re.escape(e) for e in _EMOJI_LABELS))


def _annotate_emoji(html: str) -> str:
    """Wrap known emoji in <span title="..."> for hover labels in HTML reports."""
    def _repl(m: re.Match) -> str:
        emoji = m.group(0)
        label = _EMOJI_LABELS.get(emoji, "")
        return f'<span title="{label}">{emoji}</span>' if label else emoji
    return _EMOJI_RE.sub(_repl, html)


def _escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_TITLE_MARK = re.compile(r"\x01(\d+)\x01$")


def _link(m: re.Match, titles: list[str] | None = None) -> str:
    """``[text](url)`` or, with a title parked by the caller, ``[text](url "title")`` as a link with a hover tooltip."""
    target, title = m.group(2), ""
    mark = _TITLE_MARK.search(target)
    if mark and titles is not None and int(mark.group(1)) < len(titles):
        target, title = target[:mark.start()], titles[int(mark.group(1))]
    elif mark:
        target = target[:mark.start()]
    url = _safe_url(target)
    if not url:
        return m.group(1)
    tip = f' title="{_escape_html(title).replace(chr(34), "&quot;")}"' if title else ""
    return f'<a href="{url}"{tip}>{m.group(1)}</a>'


def _image(m: re.Match) -> str:
    url = _safe_url(m.group(2))
    alt = m.group(1).replace('"', "&quot;")
    return f'<img src="{url}" alt="{alt}" style="max-width:100%">' if url else alt


def _split_table_row(line: str) -> list[str]:
    """Cells of a markdown table row; ``\\|`` inside a cell is a literal pipe, not a separator."""
    cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
    return [c.replace("\\|", "|").strip() for c in cells]


def _inline_md_to_html(text: str) -> str:
    """Convert inline markdown (bold, italic, code, images, links) to HTML.

    Slack emoji shortcodes (:rocket:, :spiral_calendar_pad:, etc.) are converted
    to Unicode before any further processing so they render correctly in HTML.
    """
    text = convert_slack_emoji(text).replace("\x00", "").replace("\x01", "")   # our own markers must never come from the input
    # Backslash-escaped markdown punctuation is literal text: park it before any markup is interpreted.
    escapes: list[str] = []

    def _park(m: re.Match) -> str:
        escapes.append(m.group(1))
        return f"\x00{len(escapes) - 1}\x00"

    text = re.sub(r"\\([\[\]`<>|*_#])", _park, text)
    # A link title ([text](url "title")) is plain text for the tooltip: park it so bold/italic/code never touch it.
    titles: list[str] = []

    def _park_title(m: re.Match) -> str:
        titles.append(m.group(2))
        return f"]({m.group(1)}\x01{len(titles) - 1}\x01)"

    text = re.sub(r'\]\(([^)\s"]+)\s+"([^"]*)"\)', _park_title, text)
    # Inline code first (prevents double-processing)
    parts: list[str] = []
    remainder = text
    while True:
        start = remainder.find("`")
        if start == -1:
            parts.append(_escape_html(remainder))
            break
        parts.append(_escape_html(remainder[:start]))
        end = remainder.find("`", start + 1)
        if end == -1:
            parts.append(_escape_html(remainder[start:]))
            break
        code = remainder[start + 1:end]
        parts.append(f"<code>{_escape_html(code)}</code>")
        remainder = remainder[end + 1:]
    text = "".join(parts)
    # Bold+italic ***
    text = re.sub(r'\*\*\*(.+?)\*\*\*', r'<strong><em>\1</em></strong>', text)
    # Bold **
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    # Italic * (not bold) — only word-boundary to avoid matching list bullets
    text = re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<em>\1</em>', text)
    # Images ![alt](url) — before links so the ! prefix is consumed first
    text = re.sub(r'!\[([^\]]*)\]\(([^)]+)\)', _image, text)
    # Standard markdown links [text](url)
    text = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', lambda m: _link(m, titles), text)
    # Slack mrkdwn links <url|text> — after HTML escaping appear as &lt;url|text&gt;
    text = re.sub(r'&lt;(https?://[^|&]+)\|([^&]+)&gt;', r'<a href="\1">\2</a>', text)
    # A title parked inside a code span (or a link that never matched) is restored as the text it was.
    text = re.sub(r"\x01(\d+)\x01", lambda m: _escape_html(f' "{titles[int(m.group(1))]}"'), text)
    return re.sub(r"\x00(\d+)\x00", lambda m: _escape_html(escapes[int(m.group(1))]), text)


def render_simple_html(title: str, md_text: str) -> str:
    """Convert Markdown to HTML with proper code blocks, tables, and lists."""
    md_text = convert_slack_emoji(md_text)
    lines = md_text.splitlines()
    output: list[str] = []
    in_code_block = False
    code_lang = ""
    in_table = False
    table_header_done = False
    list_tag = ""  # "ul" or "ol"

    def _flush_list() -> None:
        nonlocal list_tag
        if list_tag:
            output.append(f"</{list_tag}>")
            list_tag = ""

    def _flush_table() -> None:
        nonlocal in_table, table_header_done
        if in_table:
            output.append("</tbody></table>")
            in_table = False
            table_header_done = False

    for line in lines:
        # Fenced code block
        if line.startswith("```") or line.startswith("~~~"):
            fence_char = line[:3]
            if not in_code_block:
                _flush_list()
                _flush_table()
                in_code_block = True
                code_lang = line[3:].strip()
                lang_attr = f' class="language-{_escape_html(code_lang)}"' if code_lang else ""
                output.append(f"<pre><code{lang_attr}>")
            else:
                in_code_block = False
                output.append("</code></pre>")
            continue

        if in_code_block:
            output.append(_escape_html(line))
            continue

        # Horizontal rule
        if re.match(r"^[-*_]{3,}\s*$", line):
            _flush_list()
            _flush_table()
            output.append("<hr>")
            continue

        # Headings
        m = re.match(r"^(#{1,6})\s+(.+)$", line)
        if m:
            _flush_list()
            _flush_table()
            level = len(m.group(1))
            output.append(f"<h{level}>{_inline_md_to_html(m.group(2))}</h{level}>")
            continue

        # Table rows
        if line.startswith("|") and "|" in line[1:]:
            _flush_list()
            cells = _split_table_row(line)
            # Separator row (|---|---|)
            if all(re.match(r"^[:\-\s]+$", c) for c in cells if c):
                if in_table and not table_header_done:
                    output.append("</tr></thead><tbody>")
                    table_header_done = True
                continue
            if not in_table:
                output.append('<table><thead><tr>')
                in_table = True
                table_header_done = False
                tag = "th"
            else:
                tag = "td"
            cell_html = "".join(f"<{tag}>{_inline_md_to_html(c)}</{tag}>" for c in cells)
            if not table_header_done:
                output.append(f"{cell_html}")
            else:
                output.append(f"<tr>{cell_html}</tr>")
            continue

        # Non-table line — close any open table
        if in_table:
            _flush_table()

        # Unordered list
        m = re.match(r"^[ \t]*[-*+] (.+)$", line)
        if m:
            if list_tag != "ul":
                _flush_list()
                output.append("<ul>")
                list_tag = "ul"
            output.append(f"<li>{_inline_md_to_html(m.group(1))}</li>")
            continue

        # Ordered list
        m = re.match(r"^[ \t]*\d+\. (.+)$", line)
        if m:
            if list_tag != "ol":
                _flush_list()
                output.append("<ol>")
                list_tag = "ol"
            output.append(f"<li>{_inline_md_to_html(m.group(1))}</li>")
            continue

        # Close list on blank or non-list line
        _flush_list()

        # Blank line → paragraph break
        if not line.strip():
            output.append("")
            continue

        output.append(f"<p>{_inline_md_to_html(line)}</p>")

    _flush_list()
    _flush_table()
    if in_code_block:
        output.append("</code></pre>")

    body = _annotate_emoji("\n".join(output))
    return theme.document(title, body)


def build_implement_slack_text(issue_id: str, result: dict) -> str:
    """Build compact Slack mrkdwn message for implement result."""
    status = result.get("status", "UNKNOWN")
    summary = result.get("summary", "")
    files_changed = result.get("files_changed", [])
    commits = result.get("commits", 0)
    tests_status = result.get("tests_status", "")
    reason = result.get("reason", "")

    emoji = _STATUS_EMOJI.get(status, "❓")
    lines = [f"{emoji} *Implementation {issue_id} — {status}*"]

    if summary:
        lines += ["", summary]

    if reason:
        lines += ["", f"_{reason}_"]

    meta = []
    if commits:
        meta.append(f"commits: {commits}")
    if tests_status:
        meta.append(f"tests: {tests_status}")
    if files_changed:
        meta.append(f"files: {len(files_changed)}")
    if meta:
        lines += ["", " | ".join(meta)]

    return "\n".join(lines)


def write_markdown_report(reports_dir, name: str, title: str, md_text: str) -> None:
    """Write ``<name>.md`` and the rendered ``<name>.html`` into ``reports_dir`` (overwrites: a report is regenerated, not merged)."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / f"{name}.md").write_text(md_text, encoding="utf-8")
    (reports_dir / f"{name}.html").write_text(render_simple_html(title, md_text), encoding="utf-8")
