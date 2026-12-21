"""Deadlines: open tickets that have a due date, soonest first, with the organisation's own labels as pills.

Which labels matter (vulnerability, customer-facing defect, ...) is configuration, not code: ``DEADLINE_LABELS`` is a comma list
of ``label`` or ``label:kind`` (``kind`` is a pill colour from ``dashboard.components``: p1, vuln, cfd, bad, warn, ok, neutral).
"""

from __future__ import annotations

from datetime import date

from scripts.common.dashboard.components import PILL_KINDS


def parse_labels(spec: str | None) -> dict[str, tuple[str, str]]:
    """``"Vulnerability:vuln, CFD:cfd, security"`` -> ``{lowercase label: (label, kind)}``; an unknown or missing kind is neutral."""
    out = {}
    for part in (spec or "").split(","):
        name, _, kind = part.strip().partition(":")
        if name:
            out[name.lower()] = (name, kind.strip() if kind.strip() in PILL_KINDS else "neutral")
    return out


def _due(issue: dict) -> date | None:
    try:
        return date.fromisoformat(str(issue.get("due_date") or "")[:10])
    except ValueError:
        return None


def _pill(issue: dict, labels: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    for label in issue.get("labels") or []:
        if label.lower() in labels:
            name, kind = labels[label.lower()]
            return kind, name
    return None


def rows(issues: list[dict], today: date, labels: dict[str, tuple[str, str]]) -> list[dict]:
    """Open, non-sub-task tickets with a readable due date, soonest (most overdue) first."""
    dated = [(d, i) for i in issues if i.get("lane") != "done" and not i.get("is_subtask") and (d := _due(i)) is not None]
    return [{"key": i["key"], "title": i.get("summary", ""), "url": i.get("url", ""), "due": d, "pill": _pill(i, labels)}
            for d, i in sorted(dated, key=lambda x: (x[0], x[1]["key"]))]
