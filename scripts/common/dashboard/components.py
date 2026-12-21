"""Pure HTML components for dashboard reports.

Every function takes plain data and returns an escaped HTML string. Unknown values
render as "—", never as 0 (see docs/pr-metrics.md). Unsafe URL schemes are dropped.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from html import escape
from typing import Any

DASH = '<span class="muted">—</span>'
SOON_DAYS = 7

_SAFE_URL = re.compile(r"^(?:https?://|/|\./|\.\./|#|[\w.-]+(?:/|$))", re.I)
PILL_KINDS = {"p1", "vuln", "cfd", "bad", "warn", "ok", "neutral"}
_CI_DOT = {"pass": "dot-ok", "fail": "dot-bad", "pending": "dot-run"}


def safe_url(url: str) -> str | None:
    """Attribute-safe URL, or None when the scheme is not http(s)/relative (javascript:, data:, ...)."""
    url = url.strip()
    if not _SAFE_URL.match(url) or re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I) and not re.match(r"^https?:", url, re.I):
        return None
    return url.replace('"', "%22").replace("'", "%27").replace(" ", "%20")


def _cell(value: Any) -> str:
    return DASH if value is None else escape(str(value))


def _as_date(value: date | str | None) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def link(label: str, url: str, title: str = "") -> str:
    """Anchor with the PR/ticket title as hover text; the plain escaped label when ``url`` is empty or unsafe."""
    href = safe_url(url or "")
    if not href:
        return escape(label)
    hover = f' title="{escape(title, quote=True)}"' if title else ""
    return f'<a href="{href}"{hover}>{escape(label)}</a>'


def table(headers: Sequence[str], rows: Sequence[Sequence[str]], numeric: Sequence[int] = ()) -> str:
    """Generic table: ``headers`` are escaped, each cell is already-safe HTML (built with the other components); ``numeric`` columns are centered."""
    if not rows:
        return '<p class="muted">No rows.</p>'
    cls = lambda i: " class='num'" if i in numeric else ""
    head = "".join(f"<th{cls(i)}>{escape(h)}</th>" for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(f"<td{cls(i)}>{c}</td>" for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def countdown(due: date | str | None, today: date) -> str:
    """Days left / overdue to ``due``; "—" when the date is missing or malformed."""
    d = _as_date(due)
    if d is None:
        return DASH
    days = (d - today).days
    if days < 0:
        return f'<span class="overdue">{-days}d overdue</span>'
    if days == 0:
        return '<span class="soon">due today</span>'
    return f'<span class="{"soon" if days <= SOON_DAYS else "ontrack"}">{days}d left</span>'


def pill(kind: str, text: str) -> str:
    """Small colored label; unknown ``kind`` is neutral."""
    return f'<span class="pill pill-{kind if kind in PILL_KINDS else "neutral"}">{escape(text)}</span>'


def ci_dots(pr: dict) -> str:
    """CI state dot plus approval count for one PR (``ci``: pass/fail/pending/unknown/None, ``approvals``: int/None)."""
    dot = _CI_DOT.get(pr.get("ci") or "", "dot-unknown")
    approvals = pr.get("approvals")
    count = "—" if approvals is None else approvals
    return f'<span class="dot {dot}"></span><span class="muted">{count} approval{"" if approvals == 1 else "s"}</span>'


def stat_tiles(items: Sequence[tuple[str, Any]]) -> str:
    """Row of headline numbers: ``[(label, value)]``; a ``None`` value is "—"."""
    tiles = "".join(f"<div class='tile'><b>{_cell(v)}</b><span>{escape(label)}</span></div>" for label, v in items)
    return f'<div class="tiles">{tiles}</div>'


def stage_tracker(rows: Sequence[dict], stages: Sequence[str]) -> str:
    """Table of tickets with one column per stage (done = filled, current = ringed, blocked = red) joined by a line.

    Row keys: ``key``, ``title``, ``stage`` (one of ``stages`` or None when unknown), ``url``, ``blocked``.
    """
    head = "".join(f"<th class='num'>{escape(s)}</th>" for s in stages)
    last = len(stages) - 1
    body = []
    for r in rows:
        url = safe_url(r.get("url") or "")
        key = escape(str(r.get("key", "")))
        label = f'<a href="{url}">{key}</a>' if url else key
        stage = r.get("stage")
        if stage in stages:
            at = list(stages).index(stage)
            at_cls = "stage-blocked" if r.get("blocked") else "stage-current"
            cells = []
            for i in range(len(stages)):
                state = "stage-done" if i < at or (i == last and at == last) else at_cls if i == at else "stage-todo"
                cells.append(f'<td class="track {"track-done" if state == "stage-done" else ""}"><span class="stage {state}"></span></td>')
            track = "".join(cells)
        else:
            track = f'<td class="num" colspan="{len(stages)}">{DASH}</td>'
        body.append(f"<tr><td>{label}</td><td>{escape(str(r.get('title', '')))}</td>{track}</tr>")
    return (f"<table><thead><tr><th>Ticket</th><th>Title</th>{head}</tr></thead>"
            f"<tbody>{''.join(body)}</tbody></table>")


def heatgrid(columns: Sequence[str], rows: Sequence[tuple[str, Sequence[int | None]]]) -> str:
    """Metric-by-day grid; cell shade grows with the count, ``None`` is "—"."""
    head = "".join(f"<th class='num'>{escape(c)}</th>" for c in columns)
    body = []
    for name, values in rows:
        cells = "".join(
            f"<td class='heat {'' if v is None else 'heat-' + str(min(v, 4))}'>{_cell(v)}</td>" for v in values
        )
        body.append(f"<tr><td>{escape(name)}</td>{cells}</tr>")
    return f"<table><thead><tr><th>Metric</th>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def feed(items: Sequence[dict]) -> str:
    """Activity list; item keys: ``when``, ``who``, ``text``, ``tone`` (info/success/warning/error)."""
    if not items:
        return '<p class="muted">No activity in this window.</p>'
    lis = "".join(
        f"<li class='tone-{escape(i.get('tone', 'info'))}'><span class='when'>{escape(i.get('when', ''))}</span>"
        f"<span><b class='who'>{escape(i.get('who', ''))}</b> {escape(i.get('text', ''))}</span></li>"
        for i in items
    )
    return f'<ul class="feed">{lis}</ul>'


def card(title: str, body: str, subtitle: str = "") -> str:
    """Titled panel; an empty ``body`` renders a "No data" note instead of a blank box."""
    sub = f"<span class='muted'>{escape(subtitle)}</span>" if subtitle else ""
    return f'<section class="card"><h2><span>{escape(title)}</span>{sub}</h2>{body or "<p class=muted>No data.</p>"}</section>'
